package com.example.usb_cam_streamer

import android.graphics.SurfaceTexture
import android.opengl.EGL14
import android.opengl.EGLExt
import android.opengl.EGLConfig
import android.opengl.EGLContext
import android.opengl.EGLDisplay
import android.opengl.EGLSurface
import android.opengl.GLES11Ext
import android.opengl.GLES20
import android.os.Handler
import android.util.Log
import android.view.Surface
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.nio.FloatBuffer

/**
 * Crop the camera picture to a square and scale it to the encoder size.
 *
 * Camera2 can only send the sizes it knows (1280x720 on this phone), so the
 * stream cannot be 500x500 directly from the camera. This class draws the
 * middle square of every camera frame into the encoder surface, so the card
 * shows only the useful part of the picture and no lost border.
 *
 * It also drops frames, so the stream runs at the wanted frame rate.
 */
class GlCropper(
    private val outW: Int,
    private val outH: Int,
    private val inW: Int,
    private val inH: Int,
    fps: Int,
    /** The window taken from the camera picture, in camera pixels. */
    private val cropW: Int,
    private val cropH: Int,
    /** Middle of that window, in camera pixels. */
    private val cropCx: Float,
    private val cropCy: Float,
    private val handler: Handler,
    private val onError: (String) -> Unit,
) : SurfaceTexture.OnFrameAvailableListener {

    companion object {
        private const val TAG = "GlCropper"
        private const val EGL_RECORDABLE_ANDROID = 0x3142
    }

    private val frameIntervalNs = 1_000_000_000L / fps

    @Volatile var framesDrawn: Long = 0
        private set

    private var eglDisplay: EGLDisplay = EGL14.EGL_NO_DISPLAY
    private var eglContext: EGLContext = EGL14.EGL_NO_CONTEXT
    private var eglSurface: EGLSurface = EGL14.EGL_NO_SURFACE
    private var program = 0
    private var texId = 0
    private var aPosition = 0
    private var aTexCoord = 0
    private var uTexMatrix = 0
    private var texture: SurfaceTexture? = null
    private val texMatrix = FloatArray(16)
    private var lastDrawNs = 0L
    private var lastPtsNs = 0L
    private var released = false

    private val positionBuffer: FloatBuffer =
        ByteBuffer.allocateDirect(4 * 4 * 2).order(ByteOrder.nativeOrder()).asFloatBuffer()
    private val texCoordBuffer: FloatBuffer =
        ByteBuffer.allocateDirect(4 * 4 * 2).order(ByteOrder.nativeOrder()).asFloatBuffer()

    /** The camera writes its frames here. */
    var inputSurface: Surface? = null
        private set

    /** Call on the thread that will draw (the camera handler thread). */
    fun start(encoderOutput: Surface) {
        eglDisplay = EGL14.eglGetDisplay(EGL14.EGL_DEFAULT_DISPLAY)
        if (eglDisplay == EGL14.EGL_NO_DISPLAY) throw IllegalStateException("no EGL display")
        val version = IntArray(2)
        if (!EGL14.eglInitialize(eglDisplay, version, 0, version, 1)) {
            throw IllegalStateException("eglInitialize failed")
        }

        val configAttribs = intArrayOf(
            EGL14.EGL_RED_SIZE, 8,
            EGL14.EGL_GREEN_SIZE, 8,
            EGL14.EGL_BLUE_SIZE, 8,
            EGL14.EGL_ALPHA_SIZE, 8,
            EGL14.EGL_RENDERABLE_TYPE, EGL14.EGL_OPENGL_ES2_BIT,
            EGL_RECORDABLE_ANDROID, 1,
            EGL14.EGL_NONE,
        )
        val configs = arrayOfNulls<EGLConfig>(1)
        val numConfigs = IntArray(1)
        if (!EGL14.eglChooseConfig(eglDisplay, configAttribs, 0, configs, 0, 1, numConfigs, 0) ||
            numConfigs[0] <= 0
        ) {
            throw IllegalStateException("no EGL config")
        }
        eglContext = EGL14.eglCreateContext(
            eglDisplay, configs[0], EGL14.EGL_NO_CONTEXT,
            intArrayOf(EGL14.EGL_CONTEXT_CLIENT_VERSION, 2, EGL14.EGL_NONE), 0,
        )
        if (eglContext == EGL14.EGL_NO_CONTEXT) throw IllegalStateException("eglCreateContext failed")
        eglSurface = EGL14.eglCreateWindowSurface(
            eglDisplay, configs[0], encoderOutput, intArrayOf(EGL14.EGL_NONE), 0,
        )
        if (eglSurface == EGL14.EGL_NO_SURFACE) throw IllegalStateException("eglCreateWindowSurface failed")
        if (!EGL14.eglMakeCurrent(eglDisplay, eglSurface, eglSurface, eglContext)) {
            throw IllegalStateException("eglMakeCurrent failed")
        }

        program = buildProgram()
        aPosition = GLES20.glGetAttribLocation(program, "aPosition")
        aTexCoord = GLES20.glGetAttribLocation(program, "aTextureCoord")
        uTexMatrix = GLES20.glGetUniformLocation(program, "uTexMatrix")

        // Quad and the crop window in texture coordinates. The window is drawn
        // over the whole output, so a flat window comes out square: the ring
        // that the camera sees at an angle is round again, and its size in the
        // stream stays the same in pixels.
        positionBuffer.put(floatArrayOf(-1f, -1f, 1f, -1f, -1f, 1f, 1f, 1f)).position(0)
        val u0 = (cropCx - cropW / 2f) / inW
        val v0 = (cropCy - cropH / 2f) / inH
        val u1 = u0 + cropW.toFloat() / inW
        val v1 = v0 + cropH.toFloat() / inH
        texCoordBuffer.put(floatArrayOf(u0, v0, u1, v0, u0, v1, u1, v1)).position(0)

        val id = IntArray(1)
        GLES20.glGenTextures(1, id, 0)
        texId = id[0]
        GLES20.glBindTexture(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, texId)
        GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_MIN_FILTER, GLES20.GL_LINEAR)
        GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_MAG_FILTER, GLES20.GL_LINEAR)
        GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_WRAP_S, GLES20.GL_CLAMP_TO_EDGE)
        GLES20.glTexParameteri(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, GLES20.GL_TEXTURE_WRAP_T, GLES20.GL_CLAMP_TO_EDGE)

        val st = SurfaceTexture(texId)
        st.setDefaultBufferSize(inW, inH)
        st.setOnFrameAvailableListener(this, handler)
        texture = st
        inputSurface = Surface(st)
        Log.i(TAG, "crop window ${cropW}x${cropH} at (${cropCx},${cropCy}) of ${inW}x${inH} -> ${outW}x${outH} fps=${1_000_000_000L / frameIntervalNs}")
    }

    override fun onFrameAvailable(st: SurfaceTexture?) {
        handler.post { drawFrame() }
    }

    private fun drawFrame() {
        if (released) return
        val st = texture ?: return
        try {
            st.updateTexImage()            // always drain, or the camera stalls
            val now = System.nanoTime()
            if (now - lastDrawNs < frameIntervalNs) return
            lastDrawNs = now
            st.getTransformMatrix(texMatrix)

            GLES20.glViewport(0, 0, outW, outH)
            GLES20.glClearColor(0f, 0f, 0f, 1f)
            GLES20.glClear(GLES20.GL_COLOR_BUFFER_BIT)
            GLES20.glUseProgram(program)

            GLES20.glActiveTexture(GLES20.GL_TEXTURE0)
            GLES20.glBindTexture(GLES11Ext.GL_TEXTURE_EXTERNAL_OES, texId)
            GLES20.glUniformMatrix4fv(uTexMatrix, 1, false, texMatrix, 0)

            positionBuffer.position(0)
            GLES20.glVertexAttribPointer(aPosition, 2, GLES20.GL_FLOAT, false, 0, positionBuffer)
            GLES20.glEnableVertexAttribArray(aPosition)
            texCoordBuffer.position(0)
            GLES20.glVertexAttribPointer(aTexCoord, 2, GLES20.GL_FLOAT, false, 0, texCoordBuffer)
            GLES20.glEnableVertexAttribArray(aTexCoord)

            GLES20.glDrawArrays(GLES20.GL_TRIANGLE_STRIP, 0, 4)
            GLES20.glDisableVertexAttribArray(aPosition)
            GLES20.glDisableVertexAttribArray(aTexCoord)

            // A monotonic stamp that never goes backwards.
            lastPtsNs = maxOf(now, lastPtsNs + 1_000)
            EGLExt.eglPresentationTimeANDROID(eglDisplay, eglSurface, lastPtsNs)
            EGL14.eglSwapBuffers(eglDisplay, eglSurface)
            framesDrawn++
        } catch (e: Exception) {
            onError(e.message ?: "draw failed")
        }
    }

    fun release() {
        released = true
        try { texture?.setOnFrameAvailableListener(null) } catch (_: Exception) {}
        try { inputSurface?.release() } catch (_: Exception) {}
        try { texture?.release() } catch (_: Exception) {}
        destroyEgl()
        texture = null
        inputSurface = null
    }

    private fun destroyEgl() {
        if (eglDisplay != EGL14.EGL_NO_DISPLAY) {
            EGL14.eglMakeCurrent(eglDisplay, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_SURFACE, EGL14.EGL_NO_CONTEXT)
            if (eglSurface != EGL14.EGL_NO_SURFACE) EGL14.eglDestroySurface(eglDisplay, eglSurface)
            if (eglContext != EGL14.EGL_NO_CONTEXT) EGL14.eglDestroyContext(eglDisplay, eglContext)
            EGL14.eglTerminate(eglDisplay)
        }
        eglDisplay = EGL14.EGL_NO_DISPLAY
        eglContext = EGL14.EGL_NO_CONTEXT
        eglSurface = EGL14.EGL_NO_SURFACE
    }

    private fun buildProgram(): Int {
        val vertex = """
            uniform mat4 uTexMatrix;
            attribute vec4 aPosition;
            attribute vec4 aTextureCoord;
            varying vec2 vTextureCoord;
            void main() {
                gl_Position = aPosition;
                vTextureCoord = (uTexMatrix * aTextureCoord).xy;
            }
        """.trimIndent()
        val fragment = """
            #extension GL_OES_EGL_image_external : require
            precision mediump float;
            varying vec2 vTextureCoord;
            uniform samplerExternalOES sTexture;
            void main() {
                gl_FragColor = texture2D(sTexture, vTextureCoord);
            }
        """.trimIndent()
        val vs = compileShader(GLES20.GL_VERTEX_SHADER, vertex)
        val fs = compileShader(GLES20.GL_FRAGMENT_SHADER, fragment)
        val prog = GLES20.glCreateProgram()
        GLES20.glAttachShader(prog, vs)
        GLES20.glAttachShader(prog, fs)
        GLES20.glLinkProgram(prog)
        val linked = IntArray(1)
        GLES20.glGetProgramiv(prog, GLES20.GL_LINK_STATUS, linked, 0)
        if (linked[0] != GLES20.GL_TRUE) {
            val log = GLES20.glGetProgramInfoLog(prog)
            throw IllegalStateException("link failed: $log")
        }
        GLES20.glDeleteShader(vs)
        GLES20.glDeleteShader(fs)
        return prog
    }

    private fun compileShader(type: Int, source: String): Int {
        val shader = GLES20.glCreateShader(type)
        GLES20.glShaderSource(shader, source)
        GLES20.glCompileShader(shader)
        val ok = IntArray(1)
        GLES20.glGetShaderiv(shader, GLES20.GL_COMPILE_STATUS, ok, 0)
        if (ok[0] != GLES20.GL_TRUE) {
            val log = GLES20.glGetShaderInfoLog(shader)
            GLES20.glDeleteShader(shader)
            throw IllegalStateException("shader compile failed: $log")
        }
        return shader
    }
}
