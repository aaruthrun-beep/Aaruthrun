package com.example.usb_cam_streamer

import android.hardware.camera2.CameraCaptureSession
import android.hardware.camera2.CameraCharacteristics
import android.hardware.camera2.CameraDevice
import android.hardware.camera2.CameraManager
import android.hardware.camera2.CameraMetadata
import android.hardware.camera2.CaptureRequest
import android.hardware.camera2.params.StreamConfigurationMap
import android.media.MediaCodec
import android.media.MediaCodecInfo
import android.media.MediaFormat
import android.os.Handler
import android.os.HandlerThread
import android.util.Log
import android.view.Surface
import java.io.OutputStream
import java.net.InetSocketAddress
import java.net.ServerSocket
import java.net.Socket
import java.nio.ByteBuffer
import java.util.concurrent.atomic.AtomicBoolean

/**
 * AVC (H.264) streamer over USB cable.
 *
 * Camera2 -> Surface -> MediaCodec H.264 encoder (hardware) -> TCP 8899.
 * Transport is the USB cable: connect the phone, then on PC/board run
 *   adb forward tcp:8899 tcp:8899
 * and read tcp://127.0.0.1:8899 as raw H.264 Annex-B (or feed to ffmpeg/OpenCV).
 *
 * No Wi-Fi is used. No serial port is used.
 */
class AvcStreamer(private val activity: MainActivity) {

    companion object {
        const val PORT = 8899
        // What the stream carries: one 500x500 window round the bearing.
        // A small window is less data, so the video keeps up over the cable.
        const val WIDTH = 500
        const val HEIGHT = 500
        const val FPS = 20
        const val BITRATE = 1_200_000
        // What the camera sends. Camera2 only sends sizes from its own list.
        const val CAMERA_W = 1280
        const val CAMERA_H = 720
        private const val TAG = "AvcStreamer"
    }

    private val running = AtomicBoolean(false)
    private var serverSocket: ServerSocket? = null
    private var cameraDevice: CameraDevice? = null
    private var session: CameraCaptureSession? = null
    private var encoder: MediaCodec? = null
    private var encoderSurface: Surface? = null
    private var cropper: GlCropper? = null
    private var cameraSurface: Surface? = null
    private var bgThread: HandlerThread? = null
    private var bgHandler: Handler? = null

    @Volatile var clientCount: Int = 0
    @Volatile var framesSent: Long = 0
    @Volatile var bytesSent: Long = 0
    @Volatile var status: String = "idle"

    // Inspection LED: the phone's own flash, kept on with the stream.
    @Volatile var torchSupported: Boolean = false
        private set
    @Volatile private var torchOn: Boolean = true

    @Volatile private var csd0: ByteArray? = null
    @Volatile private var csd1: ByteArray? = null

    private val clients = MutableSetSocket()

    inner class MutableSetSocket {
        private val set = mutableSetOf<Socket>()
        @Synchronized fun add(s: Socket) { set.add(s) }
        @Synchronized fun remove(s: Socket) { set.remove(s) }
        @Synchronized fun count(): Int = set.size
        @Synchronized fun snapshot(): List<Socket> = set.toList()
        @Synchronized fun clear() { set.clear() }
    }

    fun isRunning(): Boolean = running.get()

    fun isTorchOn(): Boolean = torchOn

    /**
     * Turn the inspection LED (phone flash) on or off.
     *
     * The torch is part of the capture request, not a separate
     * CameraManager.setTorchMode call: Android switches a session-controlled
     * flash off as soon as a repeating request is set without it, so the mode
     * must travel with the stream.
     */
    fun setTorch(on: Boolean) {
        torchOn = on
        TorchSettings.save(activity, on)
        val sess = session ?: return
        val device = cameraDevice ?: return
        val surface = cameraSurface ?: return
        try {
            sess.setRepeatingRequest(buildRequest(device, surface), null, bgHandler)
            status = if (on && torchSupported) "torch on" else "torch off"
        } catch (e: Exception) {
            status = "error: torch ${e.message}"
            Log.e(TAG, "torch", e)
        }
    }

    fun start() {
        if (running.get()) return
        running.set(true)
        status = "starting"
        Thread({ startInternal() }, "avc-server").start()
    }

    fun stop() {
        running.set(false)
        status = "stopping"
        try { session?.close() } catch (_: Exception) {}
        try { cameraDevice?.close() } catch (_: Exception) {}
        try { cropper?.release() } catch (_: Exception) {}
        try { encoder?.stop() } catch (_: Exception) {}
        try { encoder?.release() } catch (_: Exception) {}
        try { encoderSurface?.release() } catch (_: Exception) {}
        try { serverSocket?.close() } catch (_: Exception) {}
        for (s in clients.snapshot()) { try { s.close() } catch (_: Exception) {} }
        clients.clear()
        cropper = null; cameraSurface = null
        cameraDevice = null; session = null; encoder = null; encoderSurface = null; serverSocket = null
        try { bgThread?.quitSafely() } catch (_: Exception) {}
        status = "idle"
        framesSent = 0; bytesSent = 0; clientCount = 0
    }

    private fun startInternal() {
        try {
            bgThread = HandlerThread("avc-camera").apply { start() }
            bgHandler = Handler(bgThread!!.looper)

            // --- H.264 encoder (hardware) ---
            val format = MediaFormat.createVideoFormat(MediaFormat.MIMETYPE_VIDEO_AVC, WIDTH, HEIGHT).apply {
                setInteger(MediaFormat.KEY_COLOR_FORMAT, MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface)
                setInteger(MediaFormat.KEY_BIT_RATE, BITRATE)
                setInteger(MediaFormat.KEY_FRAME_RATE, FPS)
                setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 1)
                setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, 0)
            }
            val codec = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_VIDEO_AVC)
            codec.configure(format, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE)
            encoderSurface = codec.createInputSurface()
            codec.start()
            encoder = codec
            status = "encoder started ${WIDTH}x${HEIGHT}@${FPS}"

            // --- Crop and scale: camera 1280x720 -> one 500x500 square ---
            // The crop window is stored in SharedPreferences so the phone can
            // be re-aimed without rebuilding the APK (see CropSettings).
            val cropWin = CropSettings.load(activity)
            Log.i(TAG, "crop=${cropWin.w}x${cropWin.h} at (${cropWin.cx},${cropWin.cy})")
            // The EGL context lives on the camera handler thread, so build it there.
            val cropReady = java.util.concurrent.CountDownLatch(1)
            var cropError: String? = null
            val encSurface = encoderSurface!!
            bgHandler!!.post {
                try {
                    val c = GlCropper(
                        outW = WIDTH,
                        outH = HEIGHT,
                        inW = CAMERA_W,
                        inH = CAMERA_H,
                        fps = FPS,
                        cropW = cropWin.w,
                        cropH = cropWin.h,
                        cropCx = cropWin.cx.toFloat(),
                        cropCy = cropWin.cy.toFloat(),
                        handler = bgHandler!!,
                        onError = { msg -> status = "error: crop $msg" },
                    )
                    c.start(encSurface) // the encoder surface made just above
                    cropper = c
                    cameraSurface = c.inputSurface
                } catch (e: Exception) {
                    cropError = e.message ?: "crop start failed"
                    Log.e(TAG, "crop start", e)
                } finally {
                    cropReady.countDown()
                }
            }
            cropReady.await(10, java.util.concurrent.TimeUnit.SECONDS)
            if (cropError != null || cropper == null || cameraSurface == null) {
                throw IllegalStateException("crop start failed: ${cropError ?: "timeout"}")
            }

            // --- TCP server (reached via adb forward over USB) ---
            // Retry bind: an old streamer may still hold the port briefly
            // after stop (TIME_WAIT / closing socket). SO_REUSEADDR alone
            // cannot join a live listener, so wait until it is free.
            var lastBindError: Exception? = null
            for (attempt in 1..20) {
                try {
                    val ss = ServerSocket()
                    ss.reuseAddress = true
                    ss.bind(InetSocketAddress(PORT))
                    serverSocket = ss
                    lastBindError = null
                    break
                } catch (e: Exception) {
                    lastBindError = e
                    Log.w(TAG, "bind attempt $attempt/20 failed, retrying", e)
                    Thread.sleep(500)
                }
            }
            if (serverSocket == null) throw lastBindError ?: Exception("bind failed")
            Thread({
                while (running.get()) {
                    try {
                        val client = serverSocket!!.accept()
                        clients.add(client)
                        clientCount = clients.count()
                        status = "client connected: $clientCount"
                        try {
                            val c0 = csd0
                            val c1 = csd1
                            val out = client.getOutputStream()
                            synchronized(out) {
                                if (c0 != null) out.write(c0)
                                if (c1 != null) out.write(c1)
                                out.flush()
                            }
                        } catch (_: Exception) {}
                        Thread({ handleClient(client) }, "avc-client").start()
                    } catch (e: Exception) {
                        if (running.get()) Log.w(TAG, "accept failed", e)
                        break
                    }
                }
            }, "avc-accept").start()

            // --- Encoder output pump ---
            Thread({ pumpEncoder(codec) }, "avc-pump").start()

            // --- Camera2 ---
            openCamera()
        } catch (e: Exception) {
            status = "error: ${e.message}"
            Log.e(TAG, "start failed", e)
            running.set(false)
        }
    }

    private fun handleClient(client: Socket) {
        try {
            client.tcpNoDelay = true
            val input = client.getInputStream()
            val buf = ByteArray(1024)
            while (running.get() && !client.isClosed) {
                val n = input.read(buf) // block; client mainly reads
                if (n < 0) break
            }
        } catch (_: Exception) {
        } finally {
            clients.remove(client)
            clientCount = clients.count()
            try { client.close() } catch (_: Exception) {}
        }
    }

    private fun pumpEncoder(codec: MediaCodec) {
        val info = MediaCodec.BufferInfo()
        val timeoutUs = 10_000L
        while (running.get()) {
            try {
                val idx = codec.dequeueOutputBuffer(info, timeoutUs)
                if (idx == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                    val f = codec.outputFormat
                    status = "format: $f"
                    try {
                        val sps = f.getByteBuffer("csd-0")
                        val pps = f.getByteBuffer("csd-1")
                        if (sps != null) { val b = ByteArray(sps.remaining()); sps.get(b); csd0 = b }
                        if (pps != null) { val b = ByteArray(pps.remaining()); pps.get(b); csd1 = b }
                    } catch (_: Exception) {}
                    continue
                }
                if (idx < 0) continue
                val outBuf: ByteBuffer = codec.getOutputBuffer(idx) ?: continue
                if (info.size > 0) {
                    val data = ByteArray(info.size)
                    outBuf.position(info.offset)
                    outBuf.get(data, 0, info.size)
                    broadcast(data)
                    framesSent++
                    bytesSent += data.size
                }
                codec.releaseOutputBuffer(idx, false)
            } catch (e: Exception) {
                if (running.get()) Log.w(TAG, "pump", e)
                break
            }
        }
    }

    private fun broadcast(data: ByteArray) {
        val targets = clients.snapshot()
        if (targets.isEmpty()) return
        for (s in targets) {
            try {
                val out: OutputStream = s.getOutputStream()
                synchronized(out) { out.write(data); out.flush() }
            } catch (_: Exception) {
                clients.remove(s)
                try { s.close() } catch (_: Exception) {}
            }
        }
        clientCount = clients.count()
    }

    private fun openCamera() {
        val manager = activity.getSystemService(android.content.Context.CAMERA_SERVICE) as CameraManager
        var cameraId: String? = null
        for (id in manager.cameraIdList) {
            val chars = manager.getCameraCharacteristics(id)
            val facing = chars.get(CameraCharacteristics.LENS_FACING)
            if (facing == CameraCharacteristics.LENS_FACING_BACK) { cameraId = id; break }
            if (cameraId == null) cameraId = id
        }
        if (cameraId == null) {
            status = "error: no camera"
            return
        }
        torchOn = TorchSettings.load(activity)
        torchSupported = try {
            manager.getCameraCharacteristics(cameraId).get(CameraCharacteristics.FLASH_INFO_AVAILABLE) == true
        } catch (_: Exception) {
            false
        }
        if (torchOn && !torchSupported) torchOn = false
        Log.i(TAG, "camera $cameraId flash=$torchSupported torch=$torchOn")
        // Log sizes (best effort)
        try {
            val map: StreamConfigurationMap? = manager.getCameraCharacteristics(cameraId)
                .get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP)
            Log.i(TAG, "camera $cameraId sizes=" + map?.getOutputSizes(android.graphics.SurfaceTexture::class.java)?.take(3)?.joinToString())
        } catch (_: Exception) {}

        val surface = cameraSurface ?: run { status = "error: no camera surface"; return }

        manager.openCamera(cameraId, object : CameraDevice.StateCallback() {
            override fun onOpened(device: CameraDevice) {
                cameraDevice = device
                try {
                    device.createCaptureSession(
                        listOf(surface),
                        object : CameraCaptureSession.StateCallback() {
                            override fun onConfigured(sess: CameraCaptureSession) {
                                session = sess
                                try {
                                    sess.setRepeatingRequest(buildRequest(device, surface), null, bgHandler)
                                    status = "streaming AVC ${WIDTH}x${HEIGHT} on tcp:$PORT (USB via adb forward)"
                                } catch (e: Exception) {
                                    status = "error: capture ${e.message}"
                                    Log.e(TAG, "capture", e)
                                }
                            }
                            override fun onConfigureFailed(sess: CameraCaptureSession) {
                                status = "error: session configure failed"
                            }
                        },
                        bgHandler
                    )
                } catch (e: Exception) {
                    status = "error: session ${e.message}"
                    Log.e(TAG, "session", e)
                }
            }
            override fun onDisconnected(device: CameraDevice) {
                try { device.close() } catch (_: Exception) {}
                cameraDevice = null
            }
            override fun onError(device: CameraDevice, error: Int) {
                status = "error: camera $error"
                try { device.close() } catch (_: Exception) {}
            }
        }, bgHandler)
    }

    /** One repeating request for the stream, with the torch if it is wanted. */
    private fun buildRequest(device: CameraDevice, surface: Surface): CaptureRequest {
        val builder = device.createCaptureRequest(CameraDevice.TEMPLATE_RECORD).apply {
            addTarget(surface)
            set(CaptureRequest.CONTROL_MODE, CameraMetadata.CONTROL_MODE_AUTO)
            set(CaptureRequest.CONTROL_AF_MODE, CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_PICTURE)
            if (torchOn && torchSupported) {
                set(CaptureRequest.FLASH_MODE, CameraMetadata.FLASH_MODE_TORCH)
            }
        }
        return builder.build()
    }
}
