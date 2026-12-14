package com.example.usb_cam_streamer

import android.content.Context

/**
 * The window taken from the 1280x720 camera picture and sent as the
 * 500x500 H.264 stream. All values are camera pixels; (cx, cy) is the
 * centre of the window.
 *
 * The window is flat on purpose: the phone looks at the inspection plate
 * from the side, so a 3:1 window drawn at 1:1 on the encoder surface turns
 * the ellipse seen by the camera back into a round ring.
 */
object CropSettings {
    const val PREFS = "crop"

    // Centre of the camera picture. The bearing sits here when the phone is
    // aimed at the inspection station.
    const val DEFAULT_CX = 613
    const val DEFAULT_CY = 359
    const val DEFAULT_W = 600
    const val DEFAULT_H = 200

    data class Window(val cx: Int, val cy: Int, val w: Int, val h: Int)

    fun load(ctx: Context): Window {
        val p = ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        return clamp(
            p.getInt("cx", DEFAULT_CX),
            p.getInt("cy", DEFAULT_CY),
            p.getInt("w", DEFAULT_W),
            p.getInt("h", DEFAULT_H),
        )
    }

    fun save(ctx: Context, cx: Int, cy: Int, w: Int, h: Int): Window {
        val win = clamp(cx, cy, w, h)
        ctx.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit()
            .putInt("cx", win.cx)
            .putInt("cy", win.cy)
            .putInt("w", win.w)
            .putInt("h", win.h)
            .apply()
        return win
    }

    /** Keep the window inside the camera picture, never smaller than 40 px. */
    fun clamp(cx: Int, cy: Int, w: Int, h: Int): Window {
        val width = w.coerceIn(40, AvcStreamer.CAMERA_W)
        val height = h.coerceIn(40, AvcStreamer.CAMERA_H)
        return Window(
            cx = cx.coerceIn(width / 2, AvcStreamer.CAMERA_W - width / 2),
            cy = cy.coerceIn(height / 2, AvcStreamer.CAMERA_H - height / 2),
            w = width,
            h = height,
        )
    }
}
