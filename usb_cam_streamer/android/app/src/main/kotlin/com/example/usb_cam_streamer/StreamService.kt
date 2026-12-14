package com.example.usb_cam_streamer

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import android.util.Log
import androidx.core.app.NotificationCompat

/**
 * Foreground service that keeps the phone awake and the AVC stream
 * alive when the user presses Home or the screen dims.
 * The actual encoder lives in [MainActivity.streamer] (object holder).
 */
class StreamService : Service() {

    companion object {
        private const val TAG = "StreamService"
        private const val NOTIF_ID = 8899
        private const val CHANNEL = "avc_stream"

        @Volatile var instance: StreamService? = null

        fun start(ctx: Context) {
            val i = Intent(ctx, StreamService::class.java)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                ctx.startForegroundService(i)
            } else {
                ctx.startService(i)
            }
        }

        fun stop(ctx: Context) {
            val i = Intent(ctx, StreamService::class.java)
            ctx.stopService(i)
        }
    }

    private var wakeLock: PowerManager.WakeLock? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        instance = this
        createChannel()
        startForegroundWithType()
        acquireWakeLock()
        Log.i(TAG, "service created, wake lock held")
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        startForegroundWithType()
        acquireWakeLock()
        // Keep the encoder running even if the activity was recreated.
        try {
            if (!StreamHolder.streamer.isRunning()) {
                StreamHolder.streamer.start()
            }
        } catch (e: Exception) {
            Log.w(TAG, "ensure running failed", e)
        }
        return START_STICKY
    }

    override fun onDestroy() {
        releaseWakeLock()
        if (instance === this) instance = null
        super.onDestroy()
    }

    private fun createChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val mgr = getSystemService(NotificationManager::class.java)
            val ch = NotificationChannel(CHANNEL, "AVC USB stream", NotificationManager.IMPORTANCE_LOW)
            ch.description = "Keeps USB camera stream alive"
            mgr?.createNotificationChannel(ch)
        }
    }

    private fun startForegroundWithType() {
        val notif: Notification = NotificationCompat.Builder(this, CHANNEL)
            .setContentTitle("USB AVC Streamer")
            .setContentText("Streaming H.264 over USB cable — keep phone plugged in")
            .setSmallIcon(android.R.drawable.presence_video_online)
            .setOngoing(true)
            .build()
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
                startForeground(NOTIF_ID, notif, ServiceInfo.FOREGROUND_SERVICE_TYPE_CAMERA)
            } else {
                startForeground(NOTIF_ID, notif)
            }
        } catch (e: Exception) {
            Log.w(TAG, "startForeground failed, retry plain", e)
            try { startForeground(NOTIF_ID, notif) } catch (_: Exception) {}
        }
    }

    private fun acquireWakeLock() {
        try {
            if (wakeLock != null && wakeLock!!.isHeld) return
            val pm = getSystemService(POWER_SERVICE) as PowerManager
            // PARTIAL_WAKE_LOCK keeps CPU + camera alive with screen off.
            // Also request screen on via window flag in activity.
            wakeLock = pm.newWakeLock(
                PowerManager.PARTIAL_WAKE_LOCK,
                "UsbCamStreamer::AvcStream"
            ).apply {
                setReferenceCounted(false)
                acquire(4 * 60 * 60 * 1000L) // 4 hours, service re-acquires on restart
            }
        } catch (e: Exception) {
            Log.w(TAG, "wakelock failed", e)
        }
    }

    private fun releaseWakeLock() {
        try { wakeLock?.release() } catch (_: Exception) {}
        wakeLock = null
    }
}

object StreamHolder {
    lateinit var streamer: AvcStreamer
    @Volatile var initialized: Boolean = false
}
