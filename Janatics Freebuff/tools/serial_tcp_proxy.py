#!/usr/bin/env python3
"""Expose a serial port on a TCP socket, byte for byte.

The HMI backend opens GRBL through a socket (`socket://127.0.0.1:8891`).
This proxy owns the real port with pyserial and copies bytes both ways, so
the app does not depend on the async serial layer.

The Mega on this cell drops off USB and comes back as another `ttyACM` number,
so give the proxy the stable name instead of a fixed one:

    python3 serial_tcp_proxy.py \
        /dev/serial/by-id/usb-Arduino__www.arduino.cc__0042_95038303231351604001-if00 \
        8891 115200

When the port goes away the open client is closed, so the HMI sees the drop
and reconnects, and the proxy keeps accepting new clients.
"""
import glob
import os
import socket
import sys
import threading
import time

import serial

PORT = (
    sys.argv[1]
    if len(sys.argv) > 1
    else "/dev/serial/by-id/usb-Arduino__www.arduino.cc__0042_95038303231351604001-if00"
)
TCP_PORT = int(sys.argv[2]) if len(sys.argv) > 2 else 8891
BAUD = int(sys.argv[3]) if len(sys.argv) > 3 else 115200

_lock = threading.Lock()
_ser = None
_current_conn = None  # only this client may read and write the serial port
_fail_logged = False
_ino = None  # inode of the tty when it was opened, to spot a re-enumeration
_last_open_ts = 0.0  # no reopen sooner than this, or the reset loop returns


def _current_port():
    for path in candidates():
        return path
    return PORT


def candidates():
    """Ports to try, most stable name first.

    The Mega resets when the port is opened, so its `/dev/serial/by-id` link
    can be missing for a moment, and the number can be ttyACM0 or ttyACM1.
    """
    out = []
    if os.path.exists(PORT):
        out.append(PORT)
    out += sorted(glob.glob("/dev/ttyACM*"))
    return out


def open_serial():
    """Open the port once and keep the handle.

    Opening raises DTR, and that resets the Mega. So we open once, wait for
    GRBL to boot, and never close the handle while reads still work: closing
    and reopening in a loop would reset the board again and again.
    """
    global _ser, _fail_logged, _ino, _last_open_ts
    with _lock:
        if _ser is not None and _ser.is_open:
            return _ser
        if time.time() - _last_open_ts < 15.0:
            return None
        for path in candidates():
            try:
                s = serial.Serial(path, BAUD, timeout=0.2)
            except Exception as exc:  # missing, busy, or gone
                if not _fail_logged:
                    print("serial open failed on %s: %s" % (path, exc), flush=True)
                continue
            # Leave DTR/RTS alone. Setting dtr = False holds the Arduino reset
            # line down and the board stays silent; the default is a short
            # reset pulse, after which GRBL boots on its own.
            time.sleep(2.5)          # GRBL reboot after the DTR pulse
            s.reset_input_buffer()
            _ino = os.stat(path).st_ino
            _last_open_ts = time.time()
            print("serial open %s @ %d (inode %s)" % (path, BAUD, _ino), flush=True)
            _ser = s
            _fail_logged = False
            return s
        if not _fail_logged:
            print("no serial port available yet", flush=True)
        _fail_logged = True
        _ser = None
        return None


def port_changed():
    """True when the tty behind the name is not the one this proxy opened.

    A stale handle keeps answering with empty reads and no error when the board
    re-enumerates on USB, so the handle itself never tells us it is dead.
    """
    path = _current_port()
    try:
        return not os.path.exists(path) or os.stat(path).st_ino != _ino
    except OSError:
        return True


def drop_serial(reason):
    global _ser
    with _lock:
        if _ser is not None:
            try:
                _ser.close()
            except Exception:
                pass
            _ser = None
        print("serial lost: %s" % reason, flush=True)


# The Mega sometimes keeps the port open and stops answering. GRBL always
# answers the 500 ms status poll, so a long silence means it is stuck. A soft
# reset wakes it; if that fails, the port is reopened (which resets the board).
SILENT_RESET_S = 10.0
SILENT_REOPEN_S = 30.0


def pump_serial_to_client(conn):
    """Copy board -> HMI. Returns when the client goes away."""
    global _current_conn
    empty = 0
    odd = 0
    sent = 0
    reset_sent = False
    last_report = time.time()
    last_data = time.time()
    try:
        while True:
            if conn is not _current_conn:
                return
            ser = open_serial()
            if ser is None:
                time.sleep(2.0)
                continue
            try:
                data = ser.read(512)
            except Exception as exc:
                # This CDC port often reports "ready to read but returned no data"
                # for a moment, e.g. right after the board resets on open. Treat a
                # few in a row as noise; only a long run means the port is gone.
                odd += 1
                if odd < 50:
                    time.sleep(0.01)
                    continue
                drop_serial(exc)
                return
            odd = 0
            if data:
                sent += len(data)
                last_data = time.time()
                reset_sent = False
                try:
                    conn.sendall(data)
                except Exception:
                    return
            else:
                empty += 1
                silent = time.time() - last_data
                # Long silence plus a different tty means the board came back as
                # a new device and this handle is stale. Drop it so the HMI
                # reconnects.
                if silent > 20.0 and port_changed():
                    drop_serial("device re-enumerated")
                    return
                if silent > SILENT_RESET_S and not reset_sent:
                    print("no answer for %.0fs, sending a soft reset" % silent, flush=True)
                    try:
                        with _lock:
                            ser.write(b"\x18")
                            ser.flush()
                    except Exception as exc:
                        drop_serial(exc)
                        return
                    reset_sent = True
                elif silent > SILENT_REOPEN_S:
                    drop_serial("no answer for %.0fs" % silent)
                    return
            now = time.time()
            if now - last_report >= 5.0:
                print("pump: sent=%d empty=%d" % (sent, empty), flush=True)
                last_report = now
    finally:
        # Free the port for the next client, but only if this one still owned it.
        if _current_conn is conn:
            _current_conn = None
            print("client closed", flush=True)


def pump_client_to_serial(conn):
    """Copy HMI -> board. Returns when the client goes away."""
    while True:
        if conn is not _current_conn:
            return
        try:
            data = conn.recv(512)
        except Exception:
            return
        if not data:
            return
        ser = open_serial()
        if ser is None:
            time.sleep(0.2)
            continue
        try:
            with _lock:
                ser.write(data)
                ser.flush()
        except Exception as exc:
            drop_serial(exc)
            return


def serve():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", TCP_PORT))
    srv.listen(4)
    print("proxy %s <-> 127.0.0.1:%d @ %d" % (PORT, TCP_PORT, BAUD), flush=True)
    global _current_conn
    while True:
        conn, _addr = srv.accept()
        # One serial port, one owner. A second client would steal bytes from the
        # first, and killing the owner makes the HMI reconnect in a loop, so a
        # newcomer is refused while the owner is still running.
        if _current_conn is not None:
            print("second client refused", flush=True)
            try:
                conn.close()
            except Exception:
                pass
            continue
        _current_conn = conn
        print("client connected", flush=True)
        t1 = threading.Thread(target=pump_serial_to_client, args=(conn,), daemon=True)
        t2 = threading.Thread(target=pump_client_to_serial, args=(conn,), daemon=True)
        t1.start()
        t2.start()


if __name__ == "__main__":
    serve()
