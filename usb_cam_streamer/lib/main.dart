import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

/// USB AVC Streamer — no Wi-Fi, no serial.
/// Phone camera -> hardware H.264 (AVC) encoder (native) -> TCP 8899.
/// Reach it over the USB cable with: adb forward tcp:8899 tcp:8899
/// Then read raw H.264 Annex-B from tcp://127.0.0.1:8899 on PC/board.

const int kPort = 8899;
const MethodChannel _avc = MethodChannel('usb_cam_streamer/avc');

void main() {
  runApp(const AvcUsbApp());
}

class AvcUsbApp extends StatelessWidget {
  const AvcUsbApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'USB AVC Streamer',
      debugShowCheckedModeBanner: false,
      theme: ThemeData.dark(useMaterial3: true),
      home: const AvcHomePage(),
    );
  }
}

class AvcHomePage extends StatefulWidget {
  const AvcHomePage({super.key});

  @override
  State<AvcHomePage> createState() => _AvcHomePageState();
}

class _AvcHomePageState extends State<AvcHomePage> {
  bool _running = false;
  String _status = 'Idle. Tap Start AVC stream.';
  int _clients = 0;
  int _frames = 0;
  int _bytes = 0;
  Timer? _timer;

  final _cx = TextEditingController(text: '613');
  final _cy = TextEditingController(text: '359');
  final _cw = TextEditingController(text: '600');
  final _ch = TextEditingController(text: '200');
  bool _cropBusy = false;
  bool _torchOn = true;
  bool _torchSupported = true;
  bool _torchBusy = false;

  @override
  void initState() {
    super.initState();
    _timer = Timer.periodic(const Duration(seconds: 1), (_) => _poll());
    _loadCrop();
    _loadTorch();
  }

  @override
  void dispose() {
    _timer?.cancel();
    _cx.dispose();
    _cy.dispose();
    _cw.dispose();
    _ch.dispose();
    super.dispose();
  }

  Future<void> _poll() async {
    try {
      final s = await _avc.invokeMapMethod<String, dynamic>('stats');
      if (!mounted || s == null) return;
      setState(() {
        _running = s['running'] == true;
        _status = '${s['status']}';
        _clients = (s['clients'] as num?)?.toInt() ?? 0;
        _frames = (s['frames'] as num?)?.toInt() ?? 0;
        _bytes = (s['bytes'] as num?)?.toInt() ?? 0;
      });
    } catch (_) {}
  }

  Future<void> _loadCrop() async {
    try {
      final c = await _avc.invokeMapMethod<String, dynamic>('getCrop');
      if (!mounted || c == null) return;
      setState(() {
        _cx.text = '${c['cx']}';
        _cy.text = '${c['cy']}';
        _cw.text = '${c['w']}';
        _ch.text = '${c['h']}';
      });
    } catch (_) {}
  }

  Future<void> _loadTorch() async {
    try {
      final t = await _avc.invokeMapMethod<String, dynamic>('getTorch');
      if (!mounted || t == null) return;
      setState(() {
        _torchOn = t['on'] == true;
        _torchSupported = t['supported'] == true;
      });
    } catch (_) {}
  }

  Future<void> _setTorch(bool on) async {
    setState(() => _torchBusy = true);
    try {
      final r = await _avc.invokeMapMethod<String, dynamic>('setTorch', {'on': on});
      if (!mounted) return;
      setState(() {
        _torchOn = r?['on'] == true;
        _torchSupported = r?['supported'] == true;
        _status = _torchOn ? 'Flash on' : 'Flash off';
      });
      await _poll();
    } on PlatformException catch (e) {
      setState(() => _status = 'Flash error: ${e.message}');
    } finally {
      if (mounted) setState(() => _torchBusy = false);
    }
  }

  Future<void> _applyCrop({int? cx, int? cy, int? w, int? h}) async {
    setState(() => _cropBusy = true);
    try {
      final r = await _avc.invokeMapMethod<String, dynamic>('setCrop', {
        'cx': cx ?? int.tryParse(_cx.text) ?? 613,
        'cy': cy ?? int.tryParse(_cy.text) ?? 359,
        'w': w ?? int.tryParse(_cw.text) ?? 600,
        'h': h ?? int.tryParse(_ch.text) ?? 200,
      });
      if (!mounted) return;
      if (r != null) {
        setState(() {
          _cx.text = '${r['cx']}';
          _cy.text = '${r['cy']}';
          _cw.text = '${r['w']}';
          _ch.text = '${r['h']}';
          _status = 'Crop saved, restarting stream';
        });
      }
      await _poll();
    } on PlatformException catch (e) {
      setState(() => _status = 'Crop error: ${e.message}');
    } finally {
      if (mounted) setState(() => _cropBusy = false);
    }
  }

  Future<void> _toggle(bool start) async {
    try {
      final r = await _avc.invokeMapMethod<String, dynamic>(start ? 'start' : 'stop');
      if (!mounted) return;
      setState(() {
        _status = '${r?['status'] ?? (start ? 'starting' : 'stopped')}';
        if (!start) {
          _running = false;
          _frames = 0;
          _bytes = 0;
        }
      });
      await _poll();
    } on PlatformException catch (e) {
      setState(() => _status = 'Error: ${e.message}');
    }
  }

  Widget _cropField(String label, TextEditingController c) {
    return Expanded(
      child: TextField(
        controller: c,
        keyboardType: TextInputType.number,
        decoration: InputDecoration(
          labelText: label,
          isDense: true,
          border: const OutlineInputBorder(),
        ),
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    final mb = (_bytes / 1048576).toStringAsFixed(2);
    return Scaffold(
      appBar: AppBar(title: const Text('USB AVC Streamer')),
      body: ListView(
        padding: const EdgeInsets.all(20),
        children: [
          Chip(
            avatar: Icon(
              _running ? Icons.circle : Icons.circle_outlined,
              size: 14,
              color: _running ? Colors.greenAccent : Colors.white70,
            ),
            label: Text(_running ? 'AVC STREAMING — USB ONLY' : 'NOT STREAMING'),
          ),
          const SizedBox(height: 16),
          Text('Status: $_status'),
          const SizedBox(height: 8),
          Text('Clients: $_clients    Frames: $_frames    Sent: $mb MB'),
          const SizedBox(height: 16),
          Card(
            child: SwitchListTile(
              title: const Text('Flash (torch)'),
              subtitle: Text(
                _torchSupported
                    ? 'Illuminates the part. Kept on across restarts and crop changes.'
                    : 'This camera has no flash.',
              ),
              value: _torchOn && _torchSupported,
              onChanged: (_torchSupported && !_torchBusy)
                  ? (v) => _setTorch(v)
                  : null,
            ),
          ),
          const SizedBox(height: 16),
          const Text(
            'Stream: H.264 (AVC) 500x500 @ 20fps, Annex-B.\n'
            'Transport: USB cable only. No Wi-Fi. No serial.\n\n'
            'On PC or UNO Q:\n'
            '  adb forward tcp:8899 tcp:8899\n'
            '  read tcp://127.0.0.1:8899  (raw .h264)',
          ),
          const SizedBox(height: 20),
          Card(
            child: Padding(
              padding: const EdgeInsets.all(14),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  const Text(
                    'Crop window',
                    style: TextStyle(fontSize: 16, fontWeight: FontWeight.w600),
                  ),
                  const SizedBox(height: 6),
                  const Text(
                    'Where the 500x500 stream is taken from the 1280x720 camera. '
                    'Centre and size are camera pixels. A 600x200 window is '
                    'stretched to 500x500 so the side-viewed ring looks round. '
                    'Use Full frame to see the whole camera and pick the window.',
                    style: TextStyle(fontSize: 12, color: Colors.white70),
                  ),
                  const SizedBox(height: 12),
                  Row(
                    children: [
                      _cropField('Centre X', _cx),
                      const SizedBox(width: 10),
                      _cropField('Centre Y', _cy),
                    ],
                  ),
                  const SizedBox(height: 10),
                  Row(
                    children: [
                      _cropField('Width', _cw),
                      const SizedBox(width: 10),
                      _cropField('Height', _ch),
                    ],
                  ),
                  const SizedBox(height: 12),
                  Wrap(
                    spacing: 8,
                    runSpacing: 8,
                    children: [
                      FilledButton.tonal(
                        onPressed: _cropBusy ? null : () => _applyCrop(),
                        child: const Text('Apply crop'),
                      ),
                      OutlinedButton(
                        onPressed: _cropBusy
                            ? null
                            : () => _applyCrop(cx: 640, cy: 360, w: 1280, h: 720),
                        child: const Text('Full frame'),
                      ),
                      OutlinedButton(
                        onPressed: _cropBusy
                            ? null
                            : () => _applyCrop(cx: 613, cy: 359, w: 600, h: 200),
                        child: const Text('Centre strip'),
                      ),
                    ],
                  ),
                ],
              ),
            ),
          ),
          const SizedBox(height: 20),
          FilledButton.icon(
            onPressed: () => _toggle(true),
            icon: const Icon(Icons.play_arrow),
            label: const Text('Start AVC stream (USB)'),
          ),
          const SizedBox(height: 12),
          OutlinedButton.icon(
            onPressed: () => _toggle(false),
            icon: const Icon(Icons.stop),
            label: const Text('Stop'),
          ),
        ],
      ),
    );
  }
}
