package ua.pultpc.app;

import android.app.Activity;
import android.app.PendingIntent;
import android.content.Intent;
import android.content.pm.PackageInfo;
import android.content.pm.PackageInstaller;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Build;
import android.provider.Settings;

import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.util.concurrent.ExecutorService;

/**
 * Оновлення застосунку одним натисканням. Новий APK застосунок бере у свого ПК (ПК сам оновлюється
 * з GitHub і роздає застосунок тієї ж версії), а ставить його системний PackageInstaller.
 * Android спитає «Оновити цей застосунок?»; перед першим оновленням — ще й дозвіл встановлювати
 * застосунки. Поставити APK, підписаний іншим ключем, Android не дасть.
 */
final class SelfUpdate {
    static final String ACTION_STATUS = "ua.pultpc.app.INSTALL_STATUS";
    private static final long MAX_APK = 50L * 1024 * 1024;

    /** Що відбувається: download (відсотки), permission, confirm, done, cancel, error (текст). */
    interface Listener {
        void onUpdate(String state, String detail);
    }

    private final Activity activity;
    private final ExecutorService pool;
    private final Listener listener;
    private volatile boolean running;
    private File waitingForPermission;

    SelfUpdate(Activity activity, ExecutorService pool, Listener listener) {
        this.activity = activity;
        this.pool = pool;
        this.listener = listener;
        new File(dir(), "pult.apk").delete(); // залишок попереднього оновлення
    }

    static long versionCode(PackageInfo info) {
        return Build.VERSION.SDK_INT >= 28 ? info.getLongVersionCode() : legacyVersionCode(info);
    }

    @SuppressWarnings("deprecation")
    private static long legacyVersionCode(PackageInfo info) {
        return info.versionCode;
    }

    long installedVersion() {
        try {
            return versionCode(activity.getPackageManager().getPackageInfo(activity.getPackageName(), 0));
        } catch (PackageManager.NameNotFoundException e) {
            return 0;
        }
    }

    /** Натиснули «Оновити застосунок»: url — http://ПК/pult.apk?k=ключ. */
    void start(String url) {
        if (running) {
            return;
        }
        Uri u = Uri.parse(url);
        if (!"http".equals(u.getScheme()) || !"/pult.apk".equals(u.getPath())) {
            listener.onUpdate("error", "Некоректна адреса застосунку");
            return;
        }
        running = true;
        pool.execute(() -> {
            try {
                File apk = download(url);
                check(apk);
                activity.runOnUiThread(() -> install(apk));
            } catch (Exception e) {
                fail("Не вдалося завантажити застосунок: " + e.getMessage());
            }
        });
    }

    private File dir() {
        File d = new File(activity.getCacheDir(), "update");
        d.mkdirs();
        return d;
    }

    private File download(String url) throws IOException {
        HttpURLConnection c = (HttpURLConnection) new URL(url).openConnection();
        c.setConnectTimeout(5000);
        c.setReadTimeout(30000);
        c.setUseCaches(false);
        c.setInstanceFollowRedirects(false);
        try {
            int code = c.getResponseCode();
            if (code != 200) {
                throw new IOException(code == 401 ? "ключ не підходить" : "ПК відповів " + code);
            }
            long total = c.getContentLengthLong();
            if (total > MAX_APK) {
                throw new IOException("файл завеликий");
            }
            File apk = new File(dir(), "pult.apk");
            try (InputStream in = c.getInputStream(); OutputStream out = new FileOutputStream(apk)) {
                byte[] buf = new byte[64 * 1024];
                long got = 0;
                int n;
                int shown = -1;
                while ((n = in.read(buf)) > 0) {
                    got += n;
                    if (got > MAX_APK) {
                        throw new IOException("файл завеликий");
                    }
                    out.write(buf, 0, n);
                    int percent = total > 0 ? (int) (got * 100 / total) : 0;
                    if (percent != shown) {
                        shown = percent;
                        listener.onUpdate("download", String.valueOf(percent));
                    }
                }
                if (total > 0 && got != total) {
                    throw new IOException("файл завантажився не повністю");
                }
            }
            return apk;
        } finally {
            c.disconnect();
        }
    }

    private void check(File apk) throws IOException {
        PackageInfo info = activity.getPackageManager().getPackageArchiveInfo(apk.getPath(), 0);
        if (info == null || !activity.getPackageName().equals(info.packageName)) {
            throw new IOException("це не «Пульт ПК»");
        }
        if (versionCode(info) <= installedVersion()) {
            throw new IOException("на ПК та сама версія, що й тут");
        }
    }

    private void install(File apk) {
        if (Build.VERSION.SDK_INT >= 26 && !activity.getPackageManager().canRequestPackageInstalls()) {
            // Один раз: Налаштування → «Дозволити з цього джерела». Повернемося — продовжимо (onResume).
            waitingForPermission = apk;
            listener.onUpdate("permission", null);
            try {
                activity.startActivity(new Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                        Uri.parse("package:" + activity.getPackageName())));
            } catch (RuntimeException e) {
                waitingForPermission = null;
                fail("Дозволь «Пульт ПК» встановлювати застосунки: Налаштування → Застосунки → «Пульт ПК».");
            }
            return;
        }
        pool.execute(() -> {
            try {
                commit(apk);
            } catch (Exception e) {
                fail("Не вдалося встановити: " + e.getMessage());
            }
        });
    }

    /** Повернулися в застосунок (зокрема з налаштувань дозволу). */
    void onResume() {
        File apk = waitingForPermission;
        if (apk == null) {
            return;
        }
        waitingForPermission = null;
        if (Build.VERSION.SDK_INT >= 26 && !activity.getPackageManager().canRequestPackageInstalls()) {
            fail("Без дозволу встановлювати застосунки оновитися не вийде.");
            return;
        }
        install(apk);
    }

    private void commit(File apk) throws IOException {
        PackageInstaller installer = activity.getPackageManager().getPackageInstaller();
        PackageInstaller.SessionParams params =
                new PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL);
        params.setAppPackageName(activity.getPackageName());
        params.setSize(apk.length());
        if (Build.VERSION.SDK_INT >= 31) {
            // якщо застосунок уже раз оновлював сам себе, Android 12+ може не перепитувати
            params.setRequireUserAction(PackageInstaller.SessionParams.USER_ACTION_NOT_REQUIRED);
        }
        int id = installer.createSession(params);
        PackageInstaller.Session session = installer.openSession(id);
        try {
            try (InputStream in = new FileInputStream(apk);
                 OutputStream out = session.openWrite("base.apk", 0, apk.length())) {
                byte[] buf = new byte[64 * 1024];
                int n;
                while ((n = in.read(buf)) > 0) {
                    out.write(buf, 0, n);
                }
                session.fsync(out);
            }
            // Відповідь системи прийде в MainActivity.onNewIntent → onStatus.
            Intent status = new Intent(activity, MainActivity.class).setAction(ACTION_STATUS);
            int flags = PendingIntent.FLAG_UPDATE_CURRENT | (Build.VERSION.SDK_INT >= 31 ? PendingIntent.FLAG_MUTABLE : 0);
            PendingIntent pending = PendingIntent.getActivity(activity, id, status, flags);
            session.commit(pending.getIntentSender());
        } catch (IOException | RuntimeException e) {
            session.abandon();
            throw e;
        } finally {
            session.close();
        }
    }

    /** Відповідь PackageInstaller (через MainActivity.onNewIntent). */
    void onStatus(Intent intent) {
        int status = intent.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE);
        if (status == PackageInstaller.STATUS_PENDING_USER_ACTION) {
            Intent confirm = confirmIntent(intent);
            if (confirm != null) {
                try {
                    activity.startActivity(confirm);
                    listener.onUpdate("confirm", null);
                    return;
                } catch (RuntimeException ignored) {
                    // не вдалося показати вікно — нижче скажемо про помилку
                }
            }
            fail("Android не показав вікно встановлення. Спробуй ще раз.");
        } else if (status == PackageInstaller.STATUS_SUCCESS) {
            running = false; // зазвичай сюди не доходить: Android перезапускає оновлений застосунок
            listener.onUpdate("done", null);
        } else if (status == PackageInstaller.STATUS_FAILURE_ABORTED) {
            running = false;
            listener.onUpdate("cancel", null);
        } else {
            String why = intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE);
            fail(status == PackageInstaller.STATUS_FAILURE_CONFLICT
                    ? "Цей APK підписано іншим ключем: видали застосунок і встанови його заново з ПК."
                    : status == PackageInstaller.STATUS_FAILURE_STORAGE
                    ? "Замало місця на телефоні."
                    : "Android не встановив оновлення" + (why != null ? ": " + why : "."));
        }
    }

    @SuppressWarnings("deprecation")
    private static Intent confirmIntent(Intent intent) {
        return Build.VERSION.SDK_INT >= 33
                ? intent.getParcelableExtra(Intent.EXTRA_INTENT, Intent.class)
                : (Intent) intent.getParcelableExtra(Intent.EXTRA_INTENT);
    }

    private void fail(String text) {
        running = false;
        listener.onUpdate("error", text);
    }
}
