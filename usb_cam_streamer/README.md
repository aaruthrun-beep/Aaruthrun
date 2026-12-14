# USB AVC Streamer (phone app)

Phone camera → hardware H.264 → USB cable (adb forward) → PC/board.

See the full project README: `../USB_CAM_README.md`

## Build

```bash
flutter build apk --debug
adb install -r build/app/outputs/flutter-apk/app-debug.apk
```

## Run the viewer

```bash
cd ..
python view_avc_reliable.py
```

Native encoder: `android/app/src/main/kotlin/com/example/usb_cam_streamer/AvcStreamer.kt`
Foreground service + WakeLock: `StreamService.kt`
