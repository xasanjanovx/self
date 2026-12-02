import java.lang.reflect.Field;
import uz.flow.jarvis.VoiceRecovery;
import uz.flow.jarvis.SpeechFrontEnd;

public final class VoiceRecoveryCheck {
    enum Mode { VERIFY,LIVE }
    static final class Attempt {
        private Mode mode=Mode.VERIFY;
        private Object verifyResult="unchanged";
    }
    private static void check(boolean ok,String name) { if(!ok) throw new AssertionError(name); }
    public static void main(String[] args) throws Exception {
        Field probability=SpeechFrontEnd.class.getDeclaredField("probability"); probability.setAccessible(true);
        probability.setFloat(null,-1);
        check(VoiceRecovery.noise(250,2000)==250,"speech cannot raise fallback noise floor");
        check(VoiceRecovery.noise(250,100)<250,"quiet background adapts floor");
        probability.setFloat(null,.95f);
        check(VoiceRecovery.noise(250,2000)==250,"neural speech freezes noise floor");
        probability.setFloat(null,.01f);
        check(VoiceRecovery.noise(250,700)>250,"steady non-speech noise is learned");
        Attempt service=new Attempt();
        long first=VoiceRecovery.begin(service); VoiceRecovery.enter(first);
        VoiceRecovery.result(service,null); check(service.verifyResult==null,"current verified result is delivered");
        service.verifyResult="unchanged";
        long next=VoiceRecovery.begin(service);
        VoiceRecovery.result(service,null); check(service.verifyResult!=null,"previous request cannot complete a new attempt");
        VoiceRecovery.enter(next); service.mode=Mode.LIVE;
        VoiceRecovery.result(service,null); check(service.verifyResult!=null,"late result cannot alter live mode");
        service.mode=Mode.VERIFY; VoiceRecovery.result(service,null);
        check(service.verifyResult==null,"new attempt owns its result");
        VoiceRecovery.leave(); service.verifyResult="unchanged";
        VoiceRecovery.result(service,null); check(service.verifyResult!=null,"unowned result ignored");
        check(VoiceRecovery.enrollment(0).contains("Эй, Джесс"),"selected wake phrase");
        check(VoiceRecovery.enrollment(4).contains("тихо"),"quiet samples");
        check(VoiceRecovery.enrollment(8).contains("ниже"),"lower pitch samples");
        check(VoiceRecovery.enrollment(12).contains("выше"),"higher pitch samples");
        try { VoiceRecovery.checkRead(0); throw new AssertionError("zero read was not rejected"); }
        catch(IllegalStateException expected) { }
        VoiceRecovery.checkRead(1280);
        System.out.println("VoiceRecovery checks passed");
    }
}
