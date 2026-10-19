package uz.flow.jarvis.ui;

import android.content.Context;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.os.Handler;
import android.os.Looper;
import android.view.Gravity;
import android.view.View;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import kotlin.Unit;
import kotlin.jvm.functions.Function0;

/** Binary-compatible replacement for the recovered 2.27 conversation panel. */
public final class AssistantUi {
    private final Context context;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final FrameLayout visual, orbBox;
    private final LinearLayout content, cards;
    private final ScrollView scroll;
    private final TextView status, user, answer, userLabel, answerLabel, orb;
    private final StringBuilder answerText = new StringBuilder();
    private Function0<Unit> onOrbTap = () -> Unit.INSTANCE;
    private Function0<Unit> onClose = () -> Unit.INSTANCE;
    private boolean collapsed;
    private boolean updatePending;

    public AssistantUi(Context context, Function0<Levels> levels) {
        this.context = context;
        visual = new FrameLayout(context);
        content = new LinearLayout(context);
        content.setOrientation(LinearLayout.VERTICAL);
        content.setPadding(dp(20), dp(18), dp(20), dp(20));
        content.setBackground(surface("#F7191B20", 22));
        LinearLayout heading = new LinearLayout(context);
        heading.setGravity(Gravity.CENTER_VERTICAL);
        status = text("Слушаю", 13, "#AAB2C0");
        heading.addView(status, new LinearLayout.LayoutParams(0, -2, 1));
        TextView close = text("Закрыть", 13, "#D9E1EF");
        close.setPadding(dp(10), dp(8), 0, dp(8));
        close.setOnClickListener(v -> onClose.invoke());
        heading.addView(close);
        content.addView(heading);
        scroll = new ScrollView(context) {
            @Override protected void onMeasure(int w, int h) {
                int max = (int)(getResources().getDisplayMetrics().heightPixels * .38f);
                super.onMeasure(w, MeasureSpec.makeMeasureSpec(max, MeasureSpec.AT_MOST));
            }
        };
        scroll.setFillViewport(false);
        scroll.setVerticalScrollBarEnabled(true);
        LinearLayout transcript = new LinearLayout(context);
        transcript.setOrientation(LinearLayout.VERTICAL);
        userLabel = text("ВЫ", 11, "#9AA5B6");
        userLabel.setLetterSpacing(.10f);
        user = text("", 15, "#C4CDDB");
        user.setTextIsSelectable(true);
        user.setPadding(0, dp(6), 0, dp(18));
        answerLabel = text("JESS", 11, "#A9BFE2");
        answerLabel.setLetterSpacing(.10f);
        answer = text("", 18, "#F2F5FA");
        answer.setTextIsSelectable(true);
        answer.setPadding(0, dp(7), 0, dp(4));
        transcript.addView(userLabel); transcript.addView(user);
        transcript.addView(answerLabel); transcript.addView(answer);
        scroll.addView(transcript);
        content.addView(scroll);
        cards = new LinearLayout(context); cards.setOrientation(1);
        content.addView(cards);
        FrameLayout.LayoutParams panel = new FrameLayout.LayoutParams(-1, -2);
        panel.setMargins(dp(12), dp(4), dp(12), dp(4));
        visual.addView(content, panel);
        orbBox = new FrameLayout(context);
        LinearLayout capsule = new LinearLayout(context);
        capsule.setGravity(Gravity.CENTER_VERTICAL);
        capsule.setPadding(dp(18), dp(10), dp(10), dp(10));
        capsule.setBackground(surface("#F7191B20", 26));
        orb = text("JESS", 14, "#E8EFFA");
        orb.setTypeface(Typeface.create("sans-serif-medium", Typeface.NORMAL));
        orb.setLetterSpacing(.08f);
        orb.setContentDescription("Jess: говорить или развернуть разговор");
        orb.setPadding(dp(6), dp(6), dp(14), dp(6));
        orb.setOnClickListener(v -> onOrbTap.invoke());
        capsule.addView(orb);
        TextView dismiss = text("×", 24, "#AAB2C0");
        dismiss.setGravity(Gravity.CENTER); dismiss.setContentDescription("Закрыть Jess");
        dismiss.setOnClickListener(v -> onClose.invoke());
        capsule.addView(dismiss, new LinearLayout.LayoutParams(dp(40), dp(40)));
        orbBox.addView(capsule);
        newExchange();
    }

    private int dp(int value) { return Math.round(value * context.getResources().getDisplayMetrics().density); }
    private TextView text(String value, int sp, String color) {
        TextView view = new TextView(context); view.setText(value); view.setTextSize(sp);
        view.setTextColor(Color.parseColor(color)); view.setFontFeatureSettings("kern");
        view.setLineSpacing(dp(3), 1.1f); view.setIncludeFontPadding(false); return view;
    }
    private GradientDrawable surface(String color, int radius) {
        GradientDrawable bg = new GradientDrawable(); bg.setColor(Color.parseColor(color));
        bg.setCornerRadius(dp(radius)); bg.setStroke(dp(1), Color.parseColor("#333B49")); return bg;
    }
    public Function0<Unit> getOnOrbTap() { return onOrbTap; }
    public void setOnOrbTap(Function0<Unit> fn) { onOrbTap = fn; }
    public Function0<Unit> getOnClose() { return onClose; }
    public void setOnClose(Function0<Unit> fn) { onClose = fn; }
    public FrameLayout getVisual() { return visual; }
    public FrameLayout getOrbBox() { return orbBox; }
    public boolean getCollapsed() { return collapsed; }
    public void start() { }
    public void enter() { visual.setAlpha(1); orbBox.setAlpha(1); }
    public void exit(Function0<Unit> done) { done.invoke(); }
    public void setCollapsed(boolean value) { collapsed = value; visual.setVisibility(value ? View.GONE : View.VISIBLE); }
    public void detach() { visual.animate().cancel(); orbBox.animate().cancel(); }
    public void setStatus(String value) { status.setText(value); }
    public void newExchange() {
        answerText.setLength(0); answer.setText(""); user.setText(""); cards.removeAllViews();
        userLabel.setVisibility(View.GONE); user.setVisibility(View.GONE);
        answerLabel.setVisibility(View.GONE); answer.setVisibility(View.GONE);
    }
    public void setUser(String value) {
        user.setText(value); int visibility = value.trim().isEmpty() ? View.GONE : View.VISIBLE;
        user.setVisibility(visibility); userLabel.setVisibility(visibility);
    }
    public void appendJarvis(String chunk) {
        answerText.append(chunk);
        if (updatePending) return;
        updatePending = true;
        main.postDelayed(() -> {
            updatePending = false; answer.setText(answerText.toString());
            answer.setVisibility(View.VISIBLE); answerLabel.setVisibility(View.VISIBLE);
        }, 40);
    }
    public void addCard(String icon, String title, String subtitle, boolean accent, int countdownSeconds) {
        LinearLayout card = new LinearLayout(context); card.setOrientation(1);
        card.setPadding(0, dp(14), 0, dp(4));
        card.addView(text(title, 14, "#D9E1EF"));
        TextView detail = text(subtitle, 13, "#AAB2C0"); detail.setTextIsSelectable(true);
        card.addView(detail);
        if (cards.getChildCount() >= 2) cards.removeViewAt(0);
        cards.addView(card);
    }
    public static void addCard$default(AssistantUi ui, String icon, String title, String subtitle,
                                      boolean accent, int seconds, int mask, Object ignored) {
        ui.addCard(icon, title, subtitle, (mask & 8) == 0 && accent, (mask & 16) == 0 ? seconds : 0);
    }
}
