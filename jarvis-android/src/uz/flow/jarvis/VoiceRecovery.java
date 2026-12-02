package uz.flow.jarvis;

import android.media.AudioRecord;
import android.media.AudioRecordingConfiguration;
import android.os.Build;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.util.Log;
import java.lang.reflect.Field;
import java.util.List;
import java.util.Map;
import java.util.WeakHashMap;
import org.json.JSONObject;

/** Noise adaptation and attempt ownership; never weakens speaker verification. */
public final class VoiceRecovery {
    private static final Map<Object,Long> attempts = new WeakHashMap<>();
    private static final ThreadLocal<Long> request = new ThreadLocal<>();
    private static volatile boolean micSilenced;
    public static String displayStatus(String status) {
        return micSilenced?"Android временно отключил микрофон Jess — проверьте доступ к микрофону и другие приложения":status;
    }
    public static void checkRead(int count) {
        if(count==0) throw new IllegalStateException("Microphone returned no samples; restarting recorder");
    }
    public static double noise(double previous, double level) {
        // Speech must not become the next utterance's noise threshold.
        float speech=SpeechFrontEnd.probability();
        if(speech>=.5f || (speech<0 && level>Math.max(previous*1.7,150))) return previous;
        return Math.max(40, Math.min(3000, previous * .95 + level * .05));
    }
    public static synchronized long begin(Object service) {
        long id=SystemClock.elapsedRealtimeNanos(); attempts.put(service,id); return id;
    }
    public static synchronized long epoch(Object service) { Long id=attempts.get(service); return id==null?0:id; }
    public static void enter(long id) { request.set(id); }
    public static void leave() { request.remove(); }
    public static String enrollment(int completed) {
        String style=completed<4?"обычным голосом":completed<8?"тихо, без шёпота":completed<12?"чуть ниже тоном":"чуть выше тоном";
        return "После сигнала: «Эй, Джесс» — "+style+" ("+(completed+1)+" из 16). Телефон в 20–40 см.";
    }
    public static String enrollmentStatus(Object service) {
        try {
            if(!(service instanceof android.app.Service)) {
                Field instance=Class.forName("uz.flow.jarvis.JarvisService").getDeclaredField("instance");
                instance.setAccessible(true); service=instance.get(null);
            }
            Field reading=service.getClass().getDeclaredField("readingUntil"); reading.setAccessible(true);
            if(reading.getLong(service)>0) return "Теперь прочитайте вслух текст на экране — 40 секунд";
            Field clips=service.getClass().getDeclaredField("enrollClips"); clips.setAccessible(true);
            int completed=((List<?>)clips.get(service)).size();
            return enrollment(completed);
        } catch(Exception error) { return "После сигнала скажите «Эй, Джесс»"; }
    }
    public static synchronized void result(Object service, JSONObject result) {
        Long id=request.get();
        if(id==null || id.longValue()!=epoch(service)) {
            Log.i("JessVoice","Ignored expired wake-check result"); return;
        }
        try {
            Field mode=service.getClass().getDeclaredField("mode"); mode.setAccessible(true);
            if(!"VERIFY".equals(String.valueOf(mode.get(service)))) return;
            Field field=service.getClass().getDeclaredField("verifyResult"); field.setAccessible(true); field.set(service,result);
        } catch(ReflectiveOperationException error) { Log.e("JessVoice","Wake-check delivery failed",error); }
    }
    public static void observe(AudioRecord recorder) {
        micSilenced=false;
        if(Build.VERSION.SDK_INT<29) return;
        recorder.registerAudioRecordingCallback(new java.util.concurrent.Executor() {
            private final Handler main=new Handler(Looper.getMainLooper());
            public void execute(Runnable command) { main.post(command); }
        }, new android.media.AudioManager.AudioRecordingCallback() {
            @Override public void onRecordingConfigChanged(List<AudioRecordingConfiguration> configs) {
                for(AudioRecordingConfiguration config:configs) {
                    if(config.getClientAudioSessionId()==recorder.getAudioSessionId()) {
                        micSilenced=config.isClientSilenced();
                        Log.i("JessVoice", "Microphone silenced="+config.isClientSilenced()+" source="+config.getClientAudioSource());
                    }
                }
            }
        });
    }
}
