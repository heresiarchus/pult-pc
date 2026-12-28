package ua.pultpc.app;

import org.json.JSONArray;
import org.json.JSONException;
import org.json.JSONObject;

import java.io.IOException;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * Посилання — на ПК без вікна пульта (кнопка «На ПК» у шторці): той самий /api/open, що й «Поділитися» на сторінці.
 * Список ПК дає сторінка (setPcs). Надсилаємо поточному ПК, а якщо він не відповідає — тому, що відповідає:
 * на одному компі бувають дві системи (Windows і Linux), і в кожної свій пульт.
 */
final class ToPc {
    static final Pattern URL_IN_TEXT = Pattern.compile("https?://[^\\s<>\"'«»“”]+", Pattern.CASE_INSENSITIVE);
    static final int PING_MS = 2500;
    static final int OPEN_MS = 12000;        // ПК відповідає, щойно запустив браузер (старіший — до 9 с чекає, чи заграло)
    static final long PREFER_CURRENT_MS = 700; // інший ПК уже відповів — скільки ще чекати на поточний

    static final class Pc {
        final String id;
        final String name;
        final String base;
        final String key;

        Pc(String id, String name, String base, String key) {
            this.id = id;
            this.name = name;
            this.base = base;
            this.key = key;
        }
    }

    static final class Result {
        final Pc pc;
        final String browser;   // null — не знаємо
        final Boolean playing;  // null — не знаємо (скажімо, Windows без медіасесій)

        Result(Pc pc, String browser, Boolean playing) {
            this.pc = pc;
            this.browser = browser;
            this.playing = playing;
        }

        /** Коротко, для повідомлення на екрані (Android показує не більше двох рядків). */
        String message() {
            String text = "Відкрито на «" + pc.name + "»";
            if (Boolean.FALSE.equals(playing)) {
                return text + ". ▶ на пульті запустить відео";
            }
            return browser == null ? text : text + " у " + browser;
        }
    }

    static class Failure extends Exception {
        Failure(String message) {
            super(message);
        }
    }

    /** Жоден ПК не відповів за збереженою адресою: тоді шукаємо їх у мережі. */
    static final class Unreachable extends Failure {
        Unreachable(String message) {
            super(message);
        }
    }

    /** ПК знайшлися за новими адресами (роутер видав інші): список з новими адресами — щоб зберегти. */
    interface Moved {
        void moved(List<Pc> pcs);
    }

    private static final int OK = 1, ANSWERED = 0, SILENT = -1;

    private ToPc() {
    }

    /** Перше посилання в тексті (YouTube копіює саме посилання, браузер — теж). */
    static String findUrl(CharSequence text) {
        if (text == null) {
            return null;
        }
        Matcher m = URL_IN_TEXT.matcher(text);
        if (!m.find()) {
            return null;
        }
        String url = m.group();
        return url.length() > 2000 ? url.substring(0, 2000) : url;
    }

    /** Список ПК від сторінки, [{id, name, base, key, cur}]: поточний (cur) — першим. */
    static List<Pc> parse(String json) {
        List<Pc> out = new ArrayList<>();
        if (json == null) {
            return out;
        }
        try {
            JSONArray list = new JSONArray(json);
            for (int i = 0; i < list.length(); i++) {
                JSONObject o = list.optJSONObject(i);
                if (o == null) {
                    continue;
                }
                String id = o.optString("id", "");
                String base = o.optString("base", "");
                String key = o.optString("key", "");
                if (id.isEmpty() || !base.startsWith("http://") || key.isEmpty()) {
                    continue; // старіша сторінка давала лише id і назву
                }
                String name = o.optString("name", "");
                Pc pc = new Pc(id, name.isEmpty() ? "ПК" : name, base, key);
                if (o.optBoolean("cur", false)) {
                    out.add(0, pc);
                } else {
                    out.add(pc);
                }
            }
        } catch (JSONException ignored) {
            // зіпсований список — ніби порожній
        }
        return out;
    }

    /** OK — це той ПК і ключ підходить; ANSWERED — за адресою щось відповіло, але не те; SILENT — тиша. */
    static int ping(Pc pc, String app) {
        try {
            PcHttp.Response r = PcHttp.request(pc.base + "/api/ping", pc.key, null, PING_MS, app);
            if (r.status == 200 && pc.id.equals(new JSONObject(r.text).optString("id", ""))) {
                return OK;
            }
            return ANSWERED;
        } catch (IOException e) {
            return SILENT;
        } catch (Exception e) { // відповідь не та (JSONException тощо)
            return ANSWERED;
        }
    }

    /**
     * Якому ПК надсилати: питаємо всі одночасно. Поточний, якщо відповів; інакше той, що відповів.
     * Відповів, але щось не так (ключ, стара версія) — що саме, скаже /api/open. Тиша — Unreachable.
     */
    static Pc pick(List<Pc> pcs, String app) throws Failure {
        if (pcs.isEmpty()) {
            throw new Failure("Спершу додай комп’ютер у «Пульті ПК»");
        }
        ExecutorService pool = Executors.newFixedThreadPool(pcs.size());
        try {
            List<Future<Integer>> answers = new ArrayList<>();
            for (final Pc pc : pcs) {
                answers.add(pool.submit(() -> ping(pc, app)));
            }
            long deadline = System.currentTimeMillis() + 2L * PING_MS + 500; // з'єднання + відповідь
            long waitCurrent = Long.MAX_VALUE;
            while (true) {
                long now = System.currentTimeMillis();
                Future<Integer> current = answers.get(0);
                if (current.isDone() && result(current) == OK) {
                    return pcs.get(0);
                }
                Pc other = null;
                boolean allDone = current.isDone();
                for (int i = 1; i < pcs.size(); i++) {
                    Future<Integer> f = answers.get(i);
                    allDone &= f.isDone();
                    if (other == null && f.isDone() && result(f) == OK) {
                        other = pcs.get(i);
                    }
                }
                if (other != null) {
                    if (current.isDone()) {
                        return other; // поточний не відповів (на компі зараз інша система)
                    }
                    if (waitCurrent == Long.MAX_VALUE) {
                        waitCurrent = now + PREFER_CURRENT_MS;
                    } else if (now >= waitCurrent) {
                        return other;
                    }
                }
                if (allDone || now >= deadline) {
                    if (other != null) {
                        return other;
                    }
                    if (current.isDone() && result(current) == ANSWERED) {
                        return pcs.get(0); // відповідає, але щось не так: /api/open скаже, що саме
                    }
                    throw new Unreachable(pcs.size() == 1 ? silent(pcs.get(0))
                            : "Жоден ПК не відповідає. Комп увімкнений і в тій самій Wi-Fi?");
                }
                try {
                    Thread.sleep(25);
                } catch (InterruptedException e) {
                    Thread.currentThread().interrupt();
                    throw new Failure("Перервано");
                }
            }
        } finally {
            pool.shutdownNow();
        }
    }

    /** Відкрити посилання на ПК (на ПК відео відкриється новою вкладкою, а те, що грало, стане на паузу). */
    static Result open(List<Pc> pcs, String url, String app) throws Failure {
        return open(pcs, url, app, null);
    }

    /** Те саме; ПК не відповідають — шукаємо їх у мережі, і знайдені за новою адресою віддаємо в onMoved. */
    static Result open(List<Pc> pcs, String url, String app, Moved onMoved) throws Failure {
        Pc pc;
        try {
            pc = pick(pcs, app);
        } catch (Unreachable e) {
            List<Pc> moved = relocate(pcs);
            if (moved == null) {
                throw e;
            }
            if (onMoved != null) {
                onMoved.moved(moved);
            }
            pc = pick(moved, app);
        }
        return send(pc, url, app);
    }

    /** Ті самі ПК з адресами, за якими їх знайдено в мережі; null — жоден не переїхав. */
    static List<Pc> relocate(List<Pc> pcs) {
        Discover.Known known = new Discover.Known();
        for (Pc pc : pcs) {
            known.add(pc.id, pc.base);
        }
        List<Discover.Peer> found = Discover.find(known);
        List<Pc> out = new ArrayList<>();
        boolean moved = false;
        for (Pc pc : pcs) {
            Pc now = pc;
            for (Discover.Peer p : found) {
                if (p.id.equals(pc.id) && !p.base.equals(pc.base)) {
                    now = new Pc(pc.id, pc.name, p.base, pc.key);
                    moved = true;
                    break;
                }
            }
            out.add(now);
        }
        return moved ? out : null;
    }

    /** Збережений список ПК (JSON від сторінки) з новими адресами; null — нічого не змінилось. */
    static String withBases(String json, List<Pc> pcs) {
        if (json == null) {
            return null;
        }
        try {
            JSONArray list = new JSONArray(json);
            boolean changed = false;
            for (int i = 0; i < list.length(); i++) {
                JSONObject o = list.optJSONObject(i);
                if (o == null) {
                    continue;
                }
                for (Pc pc : pcs) {
                    if (pc.id.equals(o.optString("id", "")) && !pc.base.equals(o.optString("base", ""))) {
                        o.put("base", pc.base);
                        changed = true;
                    }
                }
            }
            return changed ? list.toString() : null;
        } catch (JSONException e) {
            return null;
        }
    }

    private static Result send(Pc pc, String url, String app) throws Failure {
        PcHttp.Response r;
        try {
            // wait: false — не чекати, чи заграло відео: людині досить знати, що відкрилось (ПК 2.10+)
            String body = new JSONObject().put("url", url).put("wait", false).toString();
            r = PcHttp.request(pc.base + "/api/open", pc.key, body, OPEN_MS, app);
        } catch (IOException e) {
            throw new Failure(silent(pc));
        } catch (JSONException e) {
            throw new Failure("Некоректне посилання");
        }
        JSONObject d;
        try {
            d = new JSONObject(r.text);
        } catch (JSONException e) {
            d = new JSONObject();
        }
        if (r.status == 401) {
            throw new Failure("«" + pc.name + "»: ключ не підходить. Відкрий «Пульт ПК»");
        }
        if (r.status == 404) {
            throw new Failure("Онови пульт на «" + pc.name + "»: він ще не вміє відкривати посилання");
        }
        if (r.status < 200 || r.status > 299 || !d.optBoolean("ok", true)) {
            String error = d.isNull("error") ? "" : d.optString("error", "");
            throw new Failure(error.isEmpty() ? "Помилка " + r.status : error);
        }
        String browser = d.isNull("browser") ? null : d.optString("browser", "");
        Boolean playing = d.isNull("playing") ? null : d.optBoolean("playing", false);
        return new Result(pc, browser == null || browser.isEmpty() ? null : browser, playing);
    }

    private static String silent(Pc pc) {
        return "«" + pc.name + "» не відповідає. Комп увімкнений і в тій самій Wi-Fi?";
    }

    private static int result(Future<Integer> f) {
        try {
            return f.get();
        } catch (Exception e) {
            return SILENT;
        }
    }
}
