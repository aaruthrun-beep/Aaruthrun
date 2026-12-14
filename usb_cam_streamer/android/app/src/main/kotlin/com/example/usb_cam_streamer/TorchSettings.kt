package com.example.usb_cam_streamer

import android.content.Context

/**
 * Flash (torch) setting for the stream.
 *
 * The inspection plate is lit by the phone's own LED, so the torch is on by
 * default. It is kept in SharedPreferences so a stream restart, a crop change
 * or an app relaunch does not silently turn the light off again.
 */
object TorchSettings {
    private const val PREFS = "torch"
    private const val KEY_ON = "on"

    fun load(ctx: Context): Boolean =
        ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE).getBoolean(KEY_ON, true)

    fun save(ctx: Context, on: Boolean) {
        ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit()
            .putBoolean(KEY_ON, on)
            .apply()
    }
}
