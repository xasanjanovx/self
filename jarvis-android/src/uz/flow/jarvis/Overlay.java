package uz.flow.jarvis;

import android.content.Context;
import android.graphics.PixelFormat;
import android.provider.Settings;
import android.view.Gravity;
import android.view.WindowManager;
import uz.flow.jarvis.ui.AssistantUi;

/** Two bounded, touchable windows leave the underlying app usable. */
public final class Overlay {
    private final Context context;
    private final AssistantUi ui;
    private WindowManager wm;
    private boolean attached;
    private WindowManager.LayoutParams orbParams;
    private boolean draftMode;
    private static java.lang.ref.WeakReference<Overlay> current=new java.lang.ref.WeakReference<>(null);
    public Overlay(Context context, AssistantUi ui) { this.context=context; this.ui=ui; current=new java.lang.ref.WeakReference<>(this); }
    public static void nativePreview(boolean value) {
        Overlay overlay=current.get();
        if(overlay!=null) { overlay.draftMode=value; overlay.collapse(true); }
    }
    public boolean getAttached() { return attached; }
    public boolean canShow() { return JarvisAccessibility.INSTANCE.getInstance()!=null || Settings.canDrawOverlays(context); }
    private int dp(int n) { return Math.round(n*context.getResources().getDisplayMetrics().density); }
    public boolean attach() {
        if (attached) return true;
        if (!canShow()) return false;
        Context owner = JarvisAccessibility.INSTANCE.getInstance();
        if(owner!=null && attachWith(owner,WindowManager.LayoutParams.TYPE_ACCESSIBILITY_OVERLAY)) return true;
        return Settings.canDrawOverlays(context) && attachWith(context,WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY);
    }
    private boolean attachWith(Context owner,int type) {
        wm=(WindowManager)owner.getSystemService(Context.WINDOW_SERVICE);
        int flags=WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE | WindowManager.LayoutParams.FLAG_NOT_TOUCH_MODAL;
        WindowManager.LayoutParams panel=new WindowManager.LayoutParams(-1,-2,type,flags,PixelFormat.TRANSLUCENT);
        panel.gravity=Gravity.BOTTOM; panel.y=dp(88);
        panel.softInputMode=WindowManager.LayoutParams.SOFT_INPUT_ADJUST_RESIZE;
        orbParams=new WindowManager.LayoutParams(-2,-2,type,flags,PixelFormat.TRANSLUCENT);
        orbParams.gravity=Gravity.BOTTOM|Gravity.CENTER_HORIZONTAL; orbParams.y=dp(24);
        try {
            wm.addView(ui.getVisual(),panel); wm.addView(ui.getOrbBox(),orbParams); attached=true; return true;
        } catch (RuntimeException error) { detach(); return false; }
    }
    public void collapse(boolean value) {
        ui.setCollapsed(value);
        if (!attached) return;
        orbParams.gravity=(draftMode?Gravity.TOP:Gravity.BOTTOM)|(value?Gravity.END:Gravity.CENTER_HORIZONTAL);
        orbParams.y=dp(draftMode?48:24);
        orbParams.x=value?dp(12):0;
        try { wm.updateViewLayout(ui.getOrbBox(),orbParams); } catch (RuntimeException ignored) { }
    }
    public void detach() {
        if(wm!=null) {
            try { wm.removeView(ui.getVisual()); } catch(RuntimeException ignored) { }
            try { wm.removeView(ui.getOrbBox()); } catch(RuntimeException ignored) { }
        }
        attached=false; ui.detach();
    }
}
