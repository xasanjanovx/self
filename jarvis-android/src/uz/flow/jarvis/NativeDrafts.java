package uz.flow.jarvis;

import android.app.KeyguardManager;
import android.content.Context;
import android.content.Intent;
import android.graphics.Rect;
import android.net.Uri;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.provider.Telephony;
import android.view.accessibility.AccessibilityNodeInfo;
import android.view.accessibility.AccessibilityWindowInfo;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.Locale;
import java.util.concurrent.Executors;
import org.json.JSONObject;

/** Native preview adapter. Only the selected AyuGram/SMS window is inspected. */
public final class NativeDrafts {
    private static final Handler main=new Handler(Looper.getMainLooper());
    private static final java.util.concurrent.ExecutorService io=Executors.newSingleThreadExecutor();
    private static JSONObject current;
    private static Context context;
    private static String targetPackage;
    private static long expires;
    private static boolean ready;

    public static JSONObject capabilities(JSONObject device) {
        try { device.put("native_drafts_v1",true); device.put("native_audio_v1",true); device.put("client_revision","2.28-preview"); } catch(Exception ignored) { }
        return device;
    }
    public static boolean handle(Context ctx,JSONObject action) {
        String type=action.optString("type");
        if(!type.startsWith("message_draft_")) return false;
        Context app=ctx.getApplicationContext();
        main.post(() -> {
            if("message_draft_prepare".equals(type)) prepare(app,action);
            else if(current!=null && current.optString("id").equals(action.optString("id"))) {
                if("message_draft_send".equals(type)) send();
                else if("message_draft_cancel".equals(type)) { current=null; ready=false; Overlay.nativePreview(false); }
            } else if("message_draft_send".equals(type)) ack(app,action,"error","Черновик закрыт или устарел","");
        });
        return true;
    }
    private static boolean locked(Context ctx) { return ((KeyguardManager)ctx.getSystemService(Context.KEYGUARD_SERVICE)).isKeyguardLocked(); }
    private static void prepare(Context ctx,JSONObject draft) {
        current=draft; context=ctx; ready=false; expires=SystemClock.elapsedRealtime()+11000;
        if(locked(ctx)) { finish("locked","",""); return; }
        if(JarvisAccessibility.INSTANCE.getInstance()==null) { finish("error","Включите специальный доступ Jess для проверки черновика",""); return; }
        try {
            Intent intent;
            if("sms".equals(draft.optString("kind"))) {
                targetPackage=Telephony.Sms.getDefaultSmsPackage(ctx);
                if(targetPackage==null) throw new IllegalStateException("Не выбрано приложение SMS");
                intent=new Intent(Intent.ACTION_SENDTO, Uri.fromParts("smsto",draft.getString("number"),null));
                intent.setPackage(targetPackage); intent.putExtra("sms_body",draft.getString("text"));
            } else {
                targetPackage="com.radolyn.ayugram";
                if(ctx.getPackageManager().getLaunchIntentForPackage(targetPackage)==null)
                    throw new IllegalStateException("AyuGram не найден. Проверьте установленный пакет клиента");
                String username=draft.optString("username"), phone=draft.optString("phone");
                Uri link;
                if(!username.isEmpty()) link=Uri.parse("tg://resolve").buildUpon().appendQueryParameter("domain",username).build();
                else if(!phone.isEmpty()) link=Uri.parse("tg://resolve").buildUpon().appendQueryParameter("phone",phone).build();
                else {
                    long id=draft.getLong("chat_id");
                    if(id<=0) throw new IllegalStateException("Для этого чата нужен username или номер");
                    link=Uri.parse("tg://openmessage").buildUpon().appendQueryParameter("user_id",Long.toString(id)).build();
                }
                intent=new Intent(Intent.ACTION_VIEW,link); intent.setPackage(targetPackage);
            }
            intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK); ctx.startActivity(intent);
            Overlay.nativePreview(true);
            String id=draft.getString("id"); main.postDelayed(() -> poll(id),400);
        } catch(Exception error) { finish("error",error.getMessage(),""); }
    }
    private static void poll(String id) {
        if(current==null || !current.optString("id").equals(id)) return;
        if(locked(context)) { finish("locked","",""); return; }
        if(SystemClock.elapsedRealtime()>expires) { finish("error","Не удалось проверить получателя и поле сообщения. Проверьте открытое приложение",""); return; }
        AccessibilityNodeInfo root=root();
        if(root!=null) {
            AccessibilityNodeInfo editor=editor(root);
            if(editor!=null && recipient(root)) {
                String existing=str(editor.getText()), expected=current.optString("text");
                // Never overwrite a different pre-existing manual draft.
                boolean ownedReplacement=!current.optString("replace_text").isEmpty() && existing.equals(current.optString("replace_text"));
                if(!existing.isEmpty() && !existing.equals(expected) && !ownedReplacement) { finish("error","В поле уже есть другой черновик — проверьте его вручную",""); return; }
                if(!existing.equals(expected)) {
                    Bundle args=new Bundle(); args.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE,expected);
                    if(!editor.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT,args)) { finish("error","Приложение не разрешило заполнить сообщение",""); return; }
                    main.postDelayed(() -> poll(id),250); return;
                }
                ready=true; expires=SystemClock.elapsedRealtime()+180000;
                ack(context,current,"ready","",""); return;
            }
        }
        main.postDelayed(() -> poll(id),300);
    }
    private static AccessibilityNodeInfo root() {
        JarvisAccessibility service=JarvisAccessibility.INSTANCE.getInstance();
        if(service==null) return null;
        AccessibilityNodeInfo root=service.getRootInActiveWindow();
        if(root!=null && targetPackage.equals(str(root.getPackageName()))) return root;
        for(AccessibilityWindowInfo window:service.getWindows()) {
            if(window.getType()!=AccessibilityWindowInfo.TYPE_APPLICATION) continue;
            AccessibilityNodeInfo app=window.getRoot();
            if(app!=null && window.isFocused() && targetPackage.equals(str(app.getPackageName()))) return app;
        }
        return null;
    }
    private static String str(CharSequence text) { return text==null?"":text.toString(); }
    private static String norm(String text) { return text.toLowerCase(Locale.ROOT).replaceAll("[^\\p{L}\\p{N}]",""); }
    private static void nodes(AccessibilityNodeInfo node,List<AccessibilityNodeInfo> out) {
        if(out.size()>2000) return; out.add(node);
        for(int i=0;i<node.getChildCount();i++) { AccessibilityNodeInfo child=node.getChild(i); if(child!=null) nodes(child,out); }
    }
    private static AccessibilityNodeInfo editor(AccessibilityNodeInfo root) {
        List<AccessibilityNodeInfo> all=new ArrayList<>(); nodes(root,all);
        AccessibilityNodeInfo found=null;
        for(AccessibilityNodeInfo node:all) {
            Rect bounds=new Rect(); node.getBoundsInScreen(bounds);
            if(node.isEditable() && node.isVisibleToUser() && bounds.top>context.getResources().getDisplayMetrics().heightPixels*.25) {
                if(found!=null) return null; found=node;
            }
        }
        return found;
    }
    private static boolean recipient(AccessibilityNodeInfo root) {
        String name=norm(current.optString("name")), username=norm(current.optString("username")), phone=norm(current.optString("number",current.optString("phone")));
        List<AccessibilityNodeInfo> all=new ArrayList<>(); nodes(root,all);
        int top=(int)(context.getResources().getDisplayMetrics().heightPixels*.28);
        for(AccessibilityNodeInfo node:all) {
            Rect r=new Rect(); node.getBoundsInScreen(r);
            if(r.top>top || node.isEditable() || !node.isVisibleToUser()) continue;
            String text=norm(str(node.getText()));
            if(!text.isEmpty() && ((!name.isEmpty() && text.equals(name)) || (!username.isEmpty() && text.equals(username)) || (!phone.isEmpty() && text.equals(phone)))) return true;
        }
        return false;
    }
    private static void send() {
        if(current==null || !ready || SystemClock.elapsedRealtime()>expires) { finish("error","Черновик устарел",""); return; }
        if(locked(context)) { finish("error","Телефон заблокирован; отправки не было",""); return; }
        AccessibilityNodeInfo root=root(), editor=root==null?null:editor(root);
        if(root==null || editor==null || !recipient(root)) { finish("error","Чат или получатель изменился; отправки не было",""); return; }
        String actual=str(editor.getText());
        if(!actual.equals(current.optString("text"))) { finish("changed","",actual); return; }
        List<AccessibilityNodeInfo> all=new ArrayList<>(); nodes(root,all);
        List<AccessibilityNodeInfo> buttons=new ArrayList<>();
        for(AccessibilityNodeInfo node:all) {
            String desc=norm(str(node.getContentDescription()));
            String text=norm(str(node.getText()));
            if((desc.matches("send|sendmessage|sendsms|отправить|отправитьсообщение|отправитьsms|отправитьсмс|yuborish") || text.equals("отправить")) && node.isVisibleToUser() && node.isEnabled()) {
                AccessibilityNodeInfo button=node;
                if(!button.isClickable()) button=button.getParent();
                if(button!=null && button.isClickable() && button.isEnabled() && !buttons.contains(button)) buttons.add(button);
            }
        }
        if(buttons.size()!=1) { finish("error","Кнопку отправки нельзя определить однозначно. Нажмите её в приложении",""); return; }
        String id=current.optString("id");
        if(context.getSharedPreferences("jess_drafts",0).getBoolean(id,false)) { finish("error","Эта отправка уже подтверждена",""); return; }
        // Persist before clicking: after a crash an uncertain send cannot be repeated.
        if(!context.getSharedPreferences("jess_drafts",0).edit().putBoolean(id,true).commit()) { finish("error","Не удалось сохранить подтверждение",""); return; }
        ready=false;
        if(buttons.get(0).performAction(AccessibilityNodeInfo.ACTION_CLICK)) finish("submitted","","");
        else finish("error","Приложение не приняло нажатие. Проверьте сообщение вручную","");
    }
    private static void finish(String state,String error,String text) {
        if(current==null) return;
        ack(context,current,state,error==null?"":error,text);
        current=null; ready=false; Overlay.nativePreview(false);
    }
    private static void ack(Context ctx,JSONObject draft,String state,String error,String text) {
        final String id=draft.optString("id");
        io.execute(() -> {
            HttpURLConnection connection=null;
            try {
                Config config=new Config(ctx);
                URL url=new URL(config.getServerUrl().replaceAll("/+$","")+"/jarvis/v1/draft/event");
                connection=(HttpURLConnection)url.openConnection();
                connection.setConnectTimeout(5000); connection.setReadTimeout(5000);
                connection.setRequestMethod("POST"); connection.setDoOutput(true);
                connection.setRequestProperty("Authorization","Bearer "+config.getToken());
                connection.setRequestProperty("Content-Type","application/json");
                JSONObject body=new JSONObject().put("id",id).put("state",state).put("error",error).put("text",text);
                try(OutputStream out=connection.getOutputStream()) { out.write(body.toString().getBytes(StandardCharsets.UTF_8)); }
                connection.getResponseCode();
            } catch(Exception errorIgnored) { android.util.Log.w("JessDraft","Draft acknowledgement failed: "+errorIgnored.getClass().getSimpleName()); }
            finally { if(connection!=null) connection.disconnect(); }
        });
    }
}
