package com.example.usb_cam_streamer

import android.Manifest
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import android.os.PowerManager
import android.view.WindowManager
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat
import io.flutter.embedding.android.FlutterActivity
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.MethodChannel

class MainActivity : FlutterActivity() {

    private val channelName = "usb_cam_streamer/avc"

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        // Do not replace a live streamer: a recreated activity would
        // orphan the old camera/encoder/server and block port 8899.
        if (!StreamHolder.initialized) {
            StreamHolder.streamer = AvcStreamer(this)
            StreamHolder.initialized = true
        }
        // Keep screen on while this activity is in front.
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
    }

    override fun configureFlutterEngine(flutterEngine: FlutterEngine) {
        super.configureFlutterEngine(flutterEngine)
        MethodChannel(flutterEngine.dartExecutor.binaryMessenger, channelName)
            .setMethodCallHandler { call, result ->
                val streamer = StreamHolder.streamer
                when (call.method) {
                    "start" -> {
                        val needPerms = mutableListOf<String>()
                        if (ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA)
                            != PackageManager.PERMISSION_GRANTED
                        ) needPerms.add(Manifest.permission.CAMERA)
                        if (Build.VERSION.SDK_INT >= 33) {
                            if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS)
                                != PackageManager.PERMISSION_GRANTED
                            ) needPerms.add(Manifest.permission.POST_NOTIFICATIONS)
                        }
                        if (needPerms.isNotEmpty()) {
                            ActivityCompat.requestPermissions(this, needPerms.toTypedArray(), 42)
                            result.success(mapOf("ok" to false, "status" to "ask permissions, then tap Start again"))
                        } else {
                            streamer.start()
                            try { StreamService.start(this) } catch (_: Exception) {}
                            result.success(mapOf("ok" to true, "status" to streamer.status))
                        }
                    }
                    "stop" -> {
                        streamer.stop()
                        try { StreamService.stop(this) } catch (_: Exception) {}
                        result.success(mapOf("ok" to true, "status" to streamer.status))
                    }
                    "stats" -> {
                        result.success(
                            mapOf(
                                "running" to streamer.isRunning(),
                                "status" to streamer.status,
                                "clients" to streamer.clientCount,
                                "frames" to streamer.framesSent,
                                "bytes" to streamer.bytesSent,
                                "port" to AvcStreamer.PORT,
                                "width" to AvcStreamer.WIDTH,
                                "height" to AvcStreamer.HEIGHT,
                            )
                        )
                    }
                    "getCrop" -> {
                        val win = CropSettings.load(this)
                        result.success(
                            mapOf(
                                "cx" to win.cx,
                                "cy" to win.cy,
                                "w" to win.w,
                                "h" to win.h,
                                "camera_w" to AvcStreamer.CAMERA_W,
                                "camera_h" to AvcStreamer.CAMERA_H,
                            )
                        )
                    }
                    "getTorch" -> {
                        result.success(
                            mapOf(
                                "on" to streamer.isTorchOn(),
                                "supported" to streamer.torchSupported,
                            )
                        )
                    }
                    "setTorch" -> {
                        val on = (call.argument<Boolean>("on")) ?: true
                        streamer.setTorch(on)
                        result.success(
                            mapOf(
                                "ok" to true,
                                "on" to streamer.isTorchOn(),
                                "supported" to streamer.torchSupported,
                            )
                        )
                    }
                    "setCrop" -> {
                        fun intArg(name: String, fallback: Int): Int =
                            (call.argument<Number>(name)?.toInt()) ?: fallback
                        val win = CropSettings.save(
                            this,
                            intArg("cx", CropSettings.DEFAULT_CX),
                            intArg("cy", CropSettings.DEFAULT_CY),
                            intArg("w", CropSettings.DEFAULT_W),
                            intArg("h", CropSettings.DEFAULT_H),
                        )
                        restartStreamIfRunning()
                        result.success(
                            mapOf("ok" to true, "cx" to win.cx, "cy" to win.cy, "w" to win.w, "h" to win.h)
                        )
                    }
                    else -> result.notImplemented()
                }
            }
    }

    override fun onRequestPermissionsResult(requestCode: Int, permissions: Array<out String>, grantResults: IntArray) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode == 42) {
            val camOk = grantResults.isNotEmpty() && grantResults[0] == PackageManager.PERMISSION_GRANTED
            if (camOk) {
                StreamHolder.streamer.start()
                try { StreamService.start(this) } catch (_: Exception) {}
            }
        }
    }

    /**
     * A crop change needs a fresh GlCropper, so the camera + encoder are
     * rebuilt. Do it off the platform thread: closing Camera2 can take a
     * moment, and the UI should not hang while the stream restarts.
     */
    private fun restartStreamIfRunning() {
        val streamer = StreamHolder.streamer
        if (!streamer.isRunning()) return
        Thread({
            try {
                streamer.stop()
                streamer.start()
                StreamService.start(this)
            } catch (_: Exception) {}
        }, "crop-restart").start()
    }

    // Android may pause the camera when the screen locks. If the user
    // unlocks again, resume automatically - no manual tap needed.
    override fun onResume() {        super.onResume()
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        try {
            val pm = getSystemService(POWER_SERVICE) as PowerManager
            if (pm.isInteractive && StreamHolder.initialized && !StreamHolder.streamer.isRunning()) {
                StreamHolder.streamer.start()
                try { StreamService.start(this) } catch (_: Exception) {}
            }
        } catch (_: Exception) {}
    }

    override fun onDestroy() {
        // Do NOT stop streamer here: foreground service keeps it alive
        // when the activity is destroyed by the system.
        super.onDestroy()
    }
}
