package ua.pultpc.app;

import android.Manifest;
import android.app.Activity;
import android.app.StatusBarManager;
import android.content.ComponentName;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.content.pm.ShortcutInfo;
import android.content.pm.ShortcutManager;
import android.graphics.Insets;
import android.graphics.drawable.Icon;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.SystemClock;
import android.util.Base64;
import android.view.KeyEvent;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowInsets;
import android.provider.Settings;
import android.webkit.JavascriptInterface;
import android.webkit.PermissionRequest;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.io.ByteArrayInputStream;
import java.io.File;
import java.io.IOException;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.Collections;
import java.util.List;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicReference;

/**
 * Пульт ПК: та сама сторінка пульта (assets/web/index.html), що й у браузері, плюс:
 * - запити до ПК робить застосунок (обмеження браузера щодо локальної мережі не заважають);
 * - кнопки гучності телефона керують гучністю ПК, поки ПК на зв'язку;
 * - ПК, з якого завантажено застосунок, уже вшитий у APK (ApkPayload) — сканувати нічого не треба;
 * - оновлюється одним натисканням: новий APK бере у свого ПК (SelfUpdate);
 * - нову сторінку пульта бере у свого ПК без перевстановлення, перевіривши підпис (PageUpdate);
 * - новий ПК додається камерою: сторінка сама зчитує його QR-код (камеру даємо лише їй).
 */
public class MainActivity extends Activity {
    private static final String HOST = "appassets.androidplatform.net";
    private static final String ORIGIN = "https://" + HOST;
    private static final int BG = 0xFF0E1014;
    private static final int REQ_CAMERA = 7;
    static final String PREFS = "pult";
    static final String PREF_PCS = "pcs"; // список ПК від сторінки, з адресами й ключами: для кнопки «На ПК» у шторці
    // ПК у меню «Поділитися» (рядок угорі, де часті контакти) і в меню значка застосунку
    private static final String SHARE_CATEGORY = "ua.pultpc.app.SHARE_PC";
    private static final String EXTRA_PC = "ua.pultpc.app.PC";
    private static final String EXTRA_SHORTCUT_ID = "android.intent.extra.shortcut.ID"; // Intent.EXTRA_SHORTCUT_ID
    // так звався застосунок до 2.8: новий ставиться поруч, а старий варто видалити
    private static final String OLD_PACKAGE = "ua.pultpc.app";

    private final ExecutorService pool = Executors.newCachedThreadPool();
    private WebView web;
    private SelfUpdate update;
    private volatile PageUpdate page;
    private volatile boolean volumeKeys;
    private long lastVolume;
    private PermissionRequest pendingCamera; // сторінка просить камеру, а Android ще питає дозволу
    // що прийшло з «Поділитися» чи з ярлика ПК і ще не забрано сторінкою: JSON {text, pc}
    private final AtomicReference<String> shared = new AtomicReference<>();

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(BG);
        web = new WebView(this);
        web.setBackgroundColor(BG);
        root.addView(web, new FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT));
        setContentView(root);
        edgeToEdge(root);

        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(false);
        s.setSupportZoom(false);
        s.setMediaPlaybackRequiresUserGesture(false); // відео з камери під час сканування
        web.addJavascriptInterface(new Bridge(), "PultApp");
        web.setWebViewClient(new Client());
        web.setWebChromeClient(new Chrome());
        update = new SelfUpdate(this, pool, this::postUpdate);
        page = new PageUpdate(this, update.installedVersion());

        JSONArray pcs = new JSONArray();
        append(pcs, injectedPcs());
        append(pcs, intentPcs(getIntent()));
        // посилання з «Поділитися» сторінка забере, щойно завантажиться. Але не тоді, коли застосунок
        // відкрито з «Недавніх» чи відновлено системою: Android повторює той самий запит, а відео вже відкрито
        if (state == null && (getIntent().getFlags() & Intent.FLAG_ACTIVITY_LAUNCHED_FROM_HISTORY) == 0) {
            shared.set(sharedJson(getIntent()));
        }
        web.loadUrl(pageUrl(pcs));
        if (SelfUpdate.ACTION_STATUS.equals(getIntent().getAction())) {
            update.onStatus(getIntent());
        }
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        if (SelfUpdate.ACTION_STATUS.equals(intent.getAction())) {
            update.onStatus(intent); // відповідь системного встановлювача
            return;
        }
        setIntent(intent);
        String text = sharedJson(intent);
        if (text != null) {
            shared.set(text);
            web.evaluateJavascript("window.pultShared && pultShared()", null);
            return;
        }
        JSONArray pcs = intentPcs(intent);
        if (pcs != null && pcs.length() > 0) {
            web.loadUrl(pageUrl(pcs));
        }
    }

    @Override
    protected void onResume() {
        super.onResume();
        web.onResume();
        update.onResume();
    }

    @Override
    protected void onPause() {
        web.onPause();
        super.onPause();
    }

    @Override
    protected void onDestroy() {
        pool.shutdownNow();
        web.destroy();
        super.onDestroy();
    }

    // ---------------------------------------------------------------- кнопки телефона

    @Override
    public boolean dispatchKeyEvent(KeyEvent e) {
        int code = e.getKeyCode();
        if (volumeKeys && (code == KeyEvent.KEYCODE_VOLUME_UP || code == KeyEvent.KEYCODE_VOLUME_DOWN)) {
            if (e.getAction() == KeyEvent.ACTION_DOWN) {
                long now = SystemClock.uptimeMillis();
                // утримання кнопки: Android шле повтори часто, а ПК досить кроку раз на ~0.17 с
                if (e.getRepeatCount() == 0 || now - lastVolume >= 170) {
                    lastVolume = now;
                    String dir = code == KeyEvent.KEYCODE_VOLUME_UP ? "up" : "down";
                    web.evaluateJavascript("window.pultVolumeKey && pultVolumeKey('" + dir + "')", null);
                }
            }
            return true; // гучність самого телефона не змінюємо
        }
        return super.dispatchKeyEvent(e);
    }

    @Override
    @SuppressWarnings("deprecation")
    public void onBackPressed() {
        web.evaluateJavascript("!!(window.pultBack && pultBack())", handled -> {
            if (!"true".equals(handled)) {
                defaultBack();
            }
        });
    }

    @SuppressWarnings("deprecation")
    private void defaultBack() {
        super.onBackPressed();
    }

    // ---------------------------------------------------------------- які ПК додати

    private static String pageUrl(JSONArray pcs) {
        // ?t= — щоб сторінка завантажилась заново навіть тоді, коли змінилось лише #merge
        String url = ORIGIN + "/index.html?t=" + SystemClock.elapsedRealtime();
        if (pcs != null && pcs.length() > 0) {
            url += "#merge=" + Base64.encodeToString(pcs.toString().getBytes(StandardCharsets.UTF_8),
                    Base64.URL_SAFE | Base64.NO_WRAP | Base64.NO_PADDING);
        }
        return url;
    }

    private static void append(JSONArray to, JSONArray from) {
        if (from == null) {
            return;
        }
        for (int i = 0; i < from.length(); i++) {
            Object item = from.opt(i);
            if (item instanceof JSONObject) {
                to.put(item);
            }
        }
    }

    /** ПК, з якого завантажено цей APK (лише вперше після встановлення чи оновлення). */
    private JSONArray injectedPcs() {
        try {
            byte[] data = ApkPayload.read(new File(getApplicationInfo().sourceDir), ApkPayload.PULT_ID);
            if (data == null) {
                return null;
            }
            String digest = sha256(data);
            SharedPreferences prefs = getSharedPreferences("pult", MODE_PRIVATE);
            if (digest.equals(prefs.getString("injected", null))) {
                return null;
            }
            prefs.edit().putString("injected", digest).apply();
            return new JSONArray(new String(data, StandardCharsets.UTF_8));
        } catch (IOException | JSONException | RuntimeException e) {
            return null;
        }
    }

    /** pultpc://add?d=<base64url JSON> — кнопка «Уже є — відкрити» в пульті в браузері. */
    private static JSONArray intentPcs(Intent intent) {
        if (intent == null || !Intent.ACTION_VIEW.equals(intent.getAction()) || intent.getData() == null) {
            return null;
        }
        Uri uri = intent.getData();
        if (!"pultpc".equals(uri.getScheme()) || !"add".equals(uri.getHost())) {
            return null;
        }
        try {
            String d = uri.getQueryParameter("d");
            if (d == null) {
                return null;
            }
            byte[] json = Base64.decode(d, Base64.URL_SAFE | Base64.NO_WRAP | Base64.NO_PADDING);
            return new JSONArray(new String(json, StandardCharsets.UTF_8));
        } catch (JSONException | IllegalArgumentException e) {
            return null;
        }
    }

    /**
     * «Поділитися» → «Відкрити на ПК» чи на конкретний ПК з рядка вгорі: текст із посиланням (YouTube додає
     * до нього ще й назву відео) і, якщо вибрано ПК, його id. Ярлик ПК з меню значка — лише id.
     */
    private static String sharedJson(Intent intent) {
        if (intent == null) {
            return null;
        }
        String pc = null;
        String text = null;
        if (Intent.ACTION_SEND.equals(intent.getAction())) {
            CharSequence t = intent.getCharSequenceExtra(Intent.EXTRA_TEXT);
            if (t == null || t.length() == 0) {
                return null;
            }
            text = t.length() > 4000 ? t.subSequence(0, 4000).toString() : t.toString();
            String shortcut = intent.getStringExtra(EXTRA_SHORTCUT_ID);
            if (shortcut != null && shortcut.startsWith("pc:")) {
                pc = shortcut.substring(3);
            }
        } else if (Intent.ACTION_MAIN.equals(intent.getAction())) {
            pc = intent.getStringExtra(EXTRA_PC);
        }
        if (text == null && pc == null) {
            return null;
        }
        try {
            return new JSONObject().put("text", text).put("pc", pc).toString();
        } catch (JSONException e) {
            return null;
        }
    }

    /** Список ПК від сторінки: для кнопки «На ПК» у шторці (ToPc) і для ярликів ПК. */
    private void savePcs(String json) {
        SharedPreferences prefs = getSharedPreferences(PREFS, MODE_PRIVATE);
        if (!json.equals(prefs.getString(PREF_PCS, null))) {
            prefs.edit().putString(PREF_PCS, json).apply();
        }
        setShortcuts(prefs, json);
    }

    /** Ярлики ПК: у «Поділитися» (Android 10+) і в меню, що з'являється, якщо втримати значок застосунку. */
    private void setShortcuts(SharedPreferences prefs, String json) {
        if (Build.VERSION.SDK_INT < 25) {
            return;
        }
        try {
            JSONArray list = new JSONArray(json);
            // ярлики залежать лише від id і назв: нова адреса чи ключ ПК їх не чіпає (Android обмежує частоту змін)
            StringBuilder sig = new StringBuilder();
            for (int i = 0; i < list.length(); i++) {
                JSONObject pc = list.getJSONObject(i);
                sig.append(pc.getString("id")).append('\n').append(pc.optString("name", "ПК")).append('\n');
            }
            if (sig.toString().equals(prefs.getString("shortcuts", null))) {
                return; // нічого не змінилось
            }
            ShortcutManager sm = getSystemService(ShortcutManager.class);
            List<ShortcutInfo> out = new ArrayList<>();
            int max = sm.getMaxShortcutCountPerActivity();
            for (int i = 0; i < list.length() && out.size() < max; i++) {
                JSONObject pc = list.getJSONObject(i);
                String name = pc.optString("name", "ПК");
                Intent open = new Intent(Intent.ACTION_MAIN, null, this, MainActivity.class)
                        .putExtra(EXTRA_PC, pc.getString("id"));
                ShortcutInfo.Builder b = new ShortcutInfo.Builder(this, "pc:" + pc.getString("id"))
                        .setShortLabel(name)
                        .setLongLabel("Пульт: " + name)
                        .setIcon(Icon.createWithResource(this, R.mipmap.ic_launcher))
                        .setIntent(open)
                        .setCategories(Collections.singleton(SHARE_CATEGORY))
                        .setRank(i);
                if (Build.VERSION.SDK_INT >= 30) {
                    b.setLongLived(true); // щоб Android запам'ятовував, як часто сюди діляться
                }
                out.add(b.build());
            }
            sm.setDynamicShortcuts(out);
            prefs.edit().putString("shortcuts", sig.toString()).apply();
        } catch (JSONException | RuntimeException e) {
            // Android може обмежити частоту змін ярликів — спробуємо наступного разу
        }
    }

    private static String sha256(byte[] data) {
        try {
            byte[] h = MessageDigest.getInstance("SHA-256").digest(data);
            return Base64.encodeToString(h, Base64.NO_WRAP);
        } catch (Exception e) {
            return String.valueOf(java.util.Arrays.hashCode(data));
        }
    }

    // ---------------------------------------------------------------- вікно на весь екран

    private void edgeToEdge(View root) {
        if (Build.VERSION.SDK_INT < 30) {
            return; // старіші Android самі лишають місце під рядком стану
        }
        getWindow().setDecorFitsSystemWindows(false);
        root.setOnApplyWindowInsetsListener((v, insets) -> {
            Insets i = insets.getInsets(WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout()
                    | WindowInsets.Type.ime());
            v.setPadding(i.left, i.top, i.right, i.bottom);
            return WindowInsets.CONSUMED;
        });
    }

    // ---------------------------------------------------------------- камера для QR-коду

    private final class Chrome extends WebChromeClient {
        @Override
        public void onPermissionRequest(final PermissionRequest request) {
            runOnUiThread(() -> {
                boolean video = false;
                for (String r : request.getResources()) {
                    if (PermissionRequest.RESOURCE_VIDEO_CAPTURE.equals(r)) {
                        video = true;
                    } else {
                        video = false; // мікрофон чи щось інше — не даємо
                        break;
                    }
                }
                Uri origin = request.getOrigin();
                if (!video || origin == null || !HOST.equals(origin.getHost())) {
                    request.deny(); // камеру — лише власній сторінці пульта
                    return;
                }
                if (checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED) {
                    request.grant(new String[] {PermissionRequest.RESOURCE_VIDEO_CAPTURE});
                    return;
                }
                if (pendingCamera != null) {
                    pendingCamera.deny();
                }
                pendingCamera = request;
                requestPermissions(new String[] {Manifest.permission.CAMERA}, REQ_CAMERA);
            });
        }

        @Override
        public void onPermissionRequestCanceled(PermissionRequest request) {
            if (request == pendingCamera) {
                pendingCamera = null;
            }
        }
    }

    @Override
    public void onRequestPermissionsResult(int code, String[] permissions, int[] results) {
        super.onRequestPermissionsResult(code, permissions, results);
        if (code != REQ_CAMERA || pendingCamera == null) {
            return;
        }
        PermissionRequest r = pendingCamera;
        pendingCamera = null;
        if (results.length > 0 && results[0] == PackageManager.PERMISSION_GRANTED) {
            r.grant(new String[] {PermissionRequest.RESOURCE_VIDEO_CAPTURE});
        } else {
            r.deny();
        }
    }

    // ---------------------------------------------------------------- сторінка й зв'язок з ПК

    private final class Client extends WebViewClient {
        @Override
        public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
            Uri u = request.getUrl();
            if (!HOST.equals(u.getHost())) {
                return null;
            }
            String path = u.getPath();
            if (path == null || path.equals("/")) {
                path = "/index.html";
            }
            if (path.contains("..")) {
                return notFound();
            }
            try {
                String mime = mime(path);
                InputStream in = null;
                if (path.equals("/index.html") && page != null) {
                    in = page.open(); // новіша сторінка, взята у ПК (PageUpdate), або null — тоді вшита
                }
                if (in == null) {
                    in = getAssets().open("web" + path);
                }
                WebResourceResponse r = new WebResourceResponse(mime, mime.startsWith("text/") ? "utf-8" : null, in);
                r.setResponseHeaders(Collections.singletonMap("Cache-Control", "no-cache"));
                return r;
            } catch (IOException e) {
                return notFound();
            }
        }

        @Override
        public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
            Uri u = request.getUrl();
            if (HOST.equals(u.getHost())) {
                return false;
            }
            try { // будь-які інші посилання — у звичайному браузері, не тут
                startActivity(new Intent(Intent.ACTION_VIEW, u));
            } catch (RuntimeException ignored) {
                // немає чим відкрити
            }
            return true;
        }
    }

    private static WebResourceResponse notFound() {
        return new WebResourceResponse("text/plain", "utf-8", 404, "Not Found", null,
                new ByteArrayInputStream(new byte[0]));
    }

    private static String mime(String path) {
        if (path.endsWith(".html")) return "text/html";
        if (path.endsWith(".svg")) return "image/svg+xml";
        if (path.endsWith(".png")) return "image/png";
        if (path.endsWith(".js")) return "text/javascript";
        if (path.endsWith(".css")) return "text/css";
        if (path.endsWith(".json") || path.endsWith(".webmanifest")) return "application/json";
        return "application/octet-stream";
    }

    /** Методи, які сторінка викликає як window.PultApp.… */
    private final class Bridge {
        @JavascriptInterface
        public void request(final String id, final String url, final String key, final String body,
                            final int timeoutMs) {
            pool.execute(() -> {
                int status;
                String text;
                try {
                    PcHttp.Response r = PcHttp.request(url, key, body, timeoutMs, getPackageName());
                    status = r.status;
                    text = r.text;
                } catch (Exception e) {
                    status = 0;
                    text = String.valueOf(e.getMessage());
                }
                reply(id, status, text);
            });
        }

        /** Що прийшло з «Поділитися» чи з ярлика ПК, JSON {text, pc} (лише раз: друге звертання дає null). */
        @JavascriptInterface
        public String takeShared() {
            return shared.getAndSet(null);
        }

        /** Чи ще стоїть старий «Пульт ПК» (до 2.8). */
        @JavascriptInterface
        public boolean oldAppInstalled() {
            try {
                getPackageManager().getPackageInfo(OLD_PACKAGE, 0);
                return true;
            } catch (PackageManager.NameNotFoundException | RuntimeException e) {
                return false;
            }
        }

        /** Сторінка старого застосунку в налаштуваннях: там «Видалити». */
        @JavascriptInterface
        public void removeOldApp() {
            runOnUiThread(() -> {
                try {
                    startActivity(new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                            Uri.fromParts("package", OLD_PACKAGE, null)));
                } catch (RuntimeException ignored) {
                    // немає такого екрана
                }
            });
        }

        /**
         * Список ПК [{id, name, base, key, cur}] — для кнопки «На ПК» у шторці, ярликів у «Поділитися» й у меню
         * значка застосунку (сторінки до 2.10 давали лише id і назву).
         */
        @JavascriptInterface
        public void setPcs(final String json) {
            pool.execute(() -> savePcs(json));
        }

        /**
         * Кнопка «На ПК» у шторці: "added" — уже є, "ask" — можна попросити Android додати її (Android 13+),
         * "manual" — лише вручну (старіший Android).
         */
        @JavascriptInterface
        public String tileState() {
            if (ToPcTile.isAdded(MainActivity.this)) {
                return "added";
            }
            return Build.VERSION.SDK_INT >= 33 ? "ask" : "manual";
        }

        /** Попросити Android додати кнопку «На ПК» у шторку. Відповідь — __pultTile("added"|"already"|"no"|"manual"|"error"). */
        @JavascriptInterface
        public void addTile() {
            runOnUiThread(MainActivity.this::requestTile);
        }

        /**
         * Пошук пультів у Wi-Fi (ПК не відповідає — може, роутер видав йому нову адресу). known — збережені ПК
         * [{id, base}]. Відповідь — __pultReply(id, 200, "[{id, name, os, base}, …]"), знайомі першими.
         */
        @JavascriptInterface
        public void discover(final String id, final String known) {
            pool.execute(() -> {
                String text;
                try {
                    text = Discover.toJson(Discover.find(Discover.Known.parse(known))).toString();
                } catch (RuntimeException e) {
                    text = "[]";
                }
                reply(id, 200, text);
            });
        }

        /** Посилання відкрито на цьому ПК: Android піднімає ПК вище в рядку «Поділитися». */
        @JavascriptInterface
        public void sharedTo(final String pcId) {
            if (Build.VERSION.SDK_INT < 25) {
                return;
            }
            pool.execute(() -> {
                try {
                    getSystemService(ShortcutManager.class).reportShortcutUsed("pc:" + pcId);
                } catch (RuntimeException ignored) {
                    // немає такого ярлика
                }
            });
        }

        @JavascriptInterface
        public void setVolumeKeys(boolean on) {
            volumeKeys = on;
        }

        /** versionCode цього застосунку: сторінка порівнює його з тим, що роздає ПК. */
        @JavascriptInterface
        public int appVersion() {
            return (int) update.installedVersion();
        }

        /** Камеру заборонено «назавжди»: відкрити налаштування застосунку, щоб дозволити її там. */
        @JavascriptInterface
        public void cameraSettings() {
            runOnUiThread(() -> {
                try {
                    startActivity(new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                            Uri.fromParts("package", getPackageName(), null)));
                } catch (RuntimeException ignored) {
                    // немає такого екрана
                }
            });
        }

        /** «Оновити застосунок»: url — http://ПК/pult.apk?k=ключ. */
        @JavascriptInterface
        public void updateApp(final String url) {
            runOnUiThread(() -> update.start(url));
        }

        /** Версія сторінки, яку зараз показує застосунок (вшитої чи взятої у ПК). */
        @JavascriptInterface
        public int pageVersion() {
            return (int) page.code();
        }

        /**
         * Взяти нову сторінку пульта у ПК: url — http://ПК/api/page. Відповідь — __pultPage("saved", код)
         * (сторінка збережена, покаже її наступне завантаження), __pultPage("bad", текст) (сторінка не пройшла
         * перевірку підпису) або __pultPage("error", текст) (не вдалося завантажити: можна спробувати ще).
         */
        @JavascriptInterface
        public void updatePage(final String url, final String key) {
            pool.execute(() -> {
                try {
                    postPage("saved", String.valueOf(page.download(url, key)));
                } catch (GeneralSecurityException e) {
                    postPage("bad", String.valueOf(e.getMessage()));
                } catch (Exception e) {
                    postPage("error", String.valueOf(e.getMessage()));
                }
            });
        }
    }

    private void requestTile() {
        if (Build.VERSION.SDK_INT < 33) {
            postTile("manual");
            return;
        }
        try {
            StatusBarManager bar = getSystemService(StatusBarManager.class);
            bar.requestAddTileService(new ComponentName(this, ToPcTile.class), getString(R.string.tile_label),
                    Icon.createWithResource(this, R.drawable.ic_tile), getMainExecutor(), result -> {
                        String state;
                        if (result == StatusBarManager.TILE_ADD_REQUEST_RESULT_TILE_ADDED) {
                            state = "added";
                        } else if (result == StatusBarManager.TILE_ADD_REQUEST_RESULT_TILE_ALREADY_ADDED) {
                            state = "already";
                        } else if (result == StatusBarManager.TILE_ADD_REQUEST_RESULT_TILE_NOT_ADDED) {
                            state = "no";
                        } else {
                            state = "error"; // скажімо, людина вже кілька разів відмовилась — Android більше не питає
                        }
                        if (state.equals("added") || state.equals("already")) {
                            ToPcTile.setAdded(this, true);
                        }
                        postTile(state);
                    });
        } catch (RuntimeException e) {
            postTile("error");
        }
    }

    private void postTile(String state) {
        final String js = "window.__pultTile && __pultTile(" + JSONObject.quote(state) + ")";
        runOnUiThread(() -> {
            if (!isDestroyed()) {
                web.evaluateJavascript(js, null);
            }
        });
    }

    private void postPage(String state, String detail) {
        final String js = "window.__pultPage && __pultPage(" + JSONObject.quote(state) + "," + JSONObject.quote(detail) + ")";
        runOnUiThread(() -> {
            if (!isDestroyed()) {
                web.evaluateJavascript(js, null);
            }
        });
    }

    private void postUpdate(String state, String detail) {
        final String js = "window.__pultAppUpdate && __pultAppUpdate(" + JSONObject.quote(state) + ","
                + (detail == null ? "null" : JSONObject.quote(detail)) + ")";
        runOnUiThread(() -> {
            if (!isDestroyed()) {
                web.evaluateJavascript(js, null);
            }
        });
    }

    private void reply(String id, int status, String text) {
        final String js = "window.__pultReply && __pultReply(" + JSONObject.quote(id) + "," + status + ","
                + JSONObject.quote(text) + ")";
        runOnUiThread(() -> {
            if (!isDestroyed()) {
                web.evaluateJavascript(js, null);
            }
        });
    }

}
