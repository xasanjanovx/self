package uz.flow.jarvis;

import android.content.Context;
import android.util.Log;
import ai.onnxruntime.OnnxTensor;
import ai.onnxruntime.OrtEnvironment;
import ai.onnxruntime.OrtSession;
import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.nio.FloatBuffer;
import java.nio.LongBuffer;
import java.util.HashMap;
import java.util.Map;

/** Silero's 16kHz streaming contract: 512 samples, 64 context, 2x1x128 state. */
public final class SpeechFrontEnd {
    private static OrtEnvironment env;
    private static OrtSession session;
    private static float[][][] state=new float[2][1][128];
    private static final float[] context=new float[64];
    private static final float[] pending=new float[512];
    private static int count;
    private static float probability=-1;
    public static void init(Context ctx) {
        if(session!=null) return;
        try(InputStream in=ctx.getAssets().open("silero_vad.onnx"); ByteArrayOutputStream bytes=new ByteArrayOutputStream()) {
            byte[] buffer=new byte[16384]; int n;
            while((n=in.read(buffer))!=-1) bytes.write(buffer,0,n);
            env=OrtEnvironment.getEnvironment();
            try(OrtSession.SessionOptions options=new OrtSession.SessionOptions()) {
                options.setIntraOpNumThreads(1); options.setInterOpNumThreads(1);
                session=env.createSession(bytes.toByteArray(),options);
            }
            Log.i("JessVoice","Silero VAD ready");
        } catch(Exception|LinkageError error) { Log.w("JessVoice","Neural VAD unavailable; using guarded energy fallback",error); }
    }
    public static float probability() { return probability; }
    public static void accept(short[] pcm) {
        if(session==null) { probability=-1; return; }
        float highest=0;
        try {
            for(short sample:pcm) {
                pending[count++]=sample/32768f;
                if(count<512) continue;
                float[] input=new float[576];
                System.arraycopy(context,0,input,0,64); System.arraycopy(pending,0,input,64,512);
                Map<String,OnnxTensor> inputs=new HashMap<>();
                try(OnnxTensor audio=OnnxTensor.createTensor(env,FloatBuffer.wrap(input),new long[]{1,576});
                    OnnxTensor memory=OnnxTensor.createTensor(env,state);
                    OnnxTensor rate=OnnxTensor.createTensor(env,LongBuffer.wrap(new long[]{16000}),new long[]{})) {
                    inputs.put("input",audio); inputs.put("state",memory); inputs.put("sr",rate);
                    try(OrtSession.Result result=session.run(inputs)) {
                        highest=Math.max(highest,((float[][])result.get(0).getValue())[0][0]);
                        state=(float[][][])result.get(1).getValue();
                    }
                }
                System.arraycopy(pending,448,context,0,64); count=0;
            }
            probability=highest;
        } catch(Exception|LinkageError error) {
            Log.w("JessVoice","Neural VAD failed; using guarded fallback",error);
            try { session.close(); } catch(Exception ignored) { }
            session=null; probability=-1; count=0;
        }
    }
}
