package com.example.usb_cam_streamer

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent

/**
 * Remote crop calibration while the phone is on the machine.
 *
 * adb shell am broadcast -n com.example.usb_cam_streamer/.CropReceiver \
 *   -a com.example.usb_cam_streamer.SET_CROP --ei cx 613 --ei cy 359 --ei w 600 --ei h 200
 *
 * The app saves the window and rebuilds the stream with it, so the picture
 * can be re-framed from the HMI/PC without touching the phone.
 */
class CropReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent?) {
        if (intent?.action != ACTION) return
        val cx = intent.getIntExtra("cx", CropSettings.DEFAULT_CX)
        val cy = intent.getIntExtra("cy", CropSettings.DEFAULT_CY)
        val w = intent.getIntExtra("w", CropSettings.DEFAULT_W)
        val h = intent.getIntExtra("h", CropSettings.DEFAULT_H)
        CropSettings.save(context, cx, cy, w, h)
        if (StreamHolder.initialized) {
            val streamer = StreamHolder.streamer
            if (streamer.isRunning()) {
                Thread({
                    try {
                        streamer.stop()
                        streamer.start()
                    } catch (_: Exception) {}
                }, "crop-broadcast").start()
            }
        }
    }

    companion object {
        const val ACTION = "com.example.usb_cam_streamer.SET_CROP"
    }
}
