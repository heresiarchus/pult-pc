package ua.pultpc.app;

import android.app.Activity;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.view.Gravity;
import android.view.WindowManager;
import android.widget.Toast;

import java.util.List;

/**
 * Невидимий екран за кнопкою «На ПК» у шторці (ToPcTile). Android 10+ дає читати буфер обміну лише застосунку,
 * що на екрані, тож показуємося на мить: вікно в 1 піксель, а дотики повз нього йдуть до YouTube.
 * Лишаємося, доки ПК не відповість (зазвичай за секунду): повідомлення «Відкрито…» Android покаже лише від
 * застосунку на екрані, якщо сповіщення йому не дозволено (а з Android 13 так за замовчуванням).
 */
public class ClipActivity extends Activity {
    private static final long REPEAT_MS = 20000; // те саме посилання вдруге за 20 с — випадкове друге натискання
    private static final long FOCUS_WAIT_MS = 3000;
    // довше не тримаємося: відповідь, якщо буде, — уже у фоні. З запасом на пошук ПК у мережі, коли той змінив адресу
    private static final long ANSWER_WAIT_MS = 14000;
    private static Toast shown;                 // попереднє повідомлення ховаємо, щоб не стояли в черзі

    private final Handler main = new Handler(Looper.getMainLooper());
    private boolean taken;

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        // вікно в 1 піксель і дотики повз нього — до YouTube: навіть на ту мить, поки ми на екрані
        getWindow().setLayout(1, 1);
        getWindow().setGravity(Gravity.START | Gravity.TOP);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_NOT_TOUCH_MODAL);
        main.postDelayed(() -> {
            if (!taken) {
                taken = true;
                say(this, "Не вдалося прочитати буфер обміну. Спробуй ще раз");
                close();
            }
        }, FOCUS_WAIT_MS);
    }

    /** Буфер обміну Android дає прочитати, лише коли вікно вже отримало фокус. */
    @Override
    public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        if (hasFocus && !taken) {
            taken = true;
            take();
        }
    }

    private void take() {
        CharSequence text = clipText();
        final String url = ToPc.findUrl(text);
        if (url == null) {
            say(this, "У буфері немає посилання. У YouTube: «Поділитися» → «Копіювати посилання»");
            close();
            return;
        }
        final SharedPreferences prefs = getSharedPreferences(MainActivity.PREFS, MODE_PRIVATE);
        final List<ToPc.Pc> pcs = ToPc.parse(prefs.getString(MainActivity.PREF_PCS, null));
        if (pcs.isEmpty()) {
            // застосунок ще не знає ПК (скажімо, після оновлення його ще не відкривали): відкриємо пульт — він і надішле
            startActivity(new Intent(Intent.ACTION_SEND).setClass(this, MainActivity.class).setType("text/plain")
                    .putExtra(Intent.EXTRA_TEXT, text.toString()).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
            close();
            return;
        }
        long now = System.currentTimeMillis();
        if (url.equals(prefs.getString("tile_url", null)) && now - prefs.getLong("tile_at", 0) < REPEAT_MS) {
            say(this, "Це посилання вже надіслано на ПК");
            close();
            return;
        }
        prefs.edit().putString("tile_url", url).putLong("tile_at", now).apply();
        say(this, "Надсилаю на ПК…");

        final Context app = getApplicationContext();
        final String pkg = getPackageName();
        new Thread(() -> {
            String message;
            try {
                message = ToPc.open(pcs, url, pkg, (moved) -> {
                    // роутер видав ПК нову адресу: запам'ятати, щоб наступного разу не шукати
                    String json = ToPc.withBases(prefs.getString(MainActivity.PREF_PCS, null), moved);
                    if (json != null) {
                        prefs.edit().putString(MainActivity.PREF_PCS, json).apply();
                    }
                }).message();
            } catch (ToPc.Failure e) {
                message = e.getMessage();
                prefs.edit().remove("tile_url").apply(); // не вийшло — повторне натискання надішле знову
            }
            final String m = message;
            main.post(() -> {
                say(app, m);
                if (!isFinishing()) {
                    close();
                }
            });
        }, "to-pc").start();
        main.postDelayed(this::close, ANSWER_WAIT_MS);
    }

    @Override
    protected void onStop() {
        super.onStop();
        if (!isFinishing()) {
            close(); // людина пішла з YouTube деінде — не висіти; відповідь ПК прийде у фоні
        }
    }

    private CharSequence clipText() {
        try {
            ClipboardManager cm = (ClipboardManager) getSystemService(CLIPBOARD_SERVICE);
            ClipData clip = cm == null ? null : cm.getPrimaryClip();
            if (clip == null || clip.getItemCount() == 0) {
                return null;
            }
            return clip.getItemAt(0).coerceToText(this);
        } catch (RuntimeException e) {
            return null; // Android не дав прочитати
        }
    }

    @SuppressWarnings("deprecation")
    private void close() {
        if (isFinishing()) {
            return;
        }
        finish();
        overridePendingTransition(0, 0);
    }

    static void say(Context context, String text) {
        if (shown != null) {
            shown.cancel();
        }
        shown = Toast.makeText(context.getApplicationContext(), text, Toast.LENGTH_LONG);
        shown.show();
    }
}
