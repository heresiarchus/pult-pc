package ua.pultpc.app;

import android.content.Context;
import android.content.pm.PackageInfo;
import android.content.pm.PackageManager;
import android.content.pm.Signature;
import android.content.pm.SigningInfo;
import android.net.Uri;
import android.os.Build;
import android.util.Base64;

import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.PublicKey;
import java.security.cert.CertificateFactory;

/**
 * Нова сторінка пульта без перевстановлення застосунку. Сторінка вшита в APK (assets/web/index.html), але
 * ПК, оновившись, віддає свою, новішу (GET /api/page). Застосунок зберігає її в себе (files/page/КОД.html)
 * і далі показує її замість вшитої, поки сам застосунок не оновиться до ще новішої версії.
 *
 * Сторінка в застосунку має більше прав, ніж у браузері (камера, запити до ПК), тож чужої не беремо:
 * її підписано тим самим ключем, що й APK (build_android.py), і підпис звіряється із сертифікатом,
 * яким підписано встановлений застосунок. Підробити її, не маючи ключа, не вийде навіть у тій самій мережі.
 */
final class PageUpdate {
    private static final int MAX_PAGE = 4 << 20;
    private static final String PREFIX = "PultPC page\n"; // підписане: PREFIX + код + "\n" + сторінка

    private final Context context;
    private final long installed; // versionCode застосунку: така сама й вшита сторінка
    private final File dir;

    PageUpdate(Context context, long installed) {
        this.context = context;
        this.installed = installed;
        dir = new File(context.getFilesDir(), "page");
        // збережені сторінки, не новіші за вшиту (застосунок тим часом оновився), і недозаписані файли
        File[] files = dir.listFiles();
        if (files != null) {
            for (File f : files) {
                if (codeOf(f) <= installed) {
                    f.delete();
                }
            }
        }
    }

    private static long codeOf(File f) {
        String name = f.getName();
        if (!name.matches("\\d{1,9}\\.html")) {
            return -1;
        }
        return Long.parseLong(name.substring(0, name.length() - 5));
    }

    /** Збережена сторінка, новіша за вшиту в застосунок, або null. */
    private synchronized File newest() {
        File best = null;
        File[] files = dir.listFiles();
        if (files != null) {
            for (File f : files) {
                if (codeOf(f) > installed && (best == null || codeOf(f) > codeOf(best))) {
                    best = f;
                }
            }
        }
        return best;
    }

    /** Версія сторінки, яку показує застосунок (versionCode: 2.9.1 → 20901). */
    long code() {
        File f = newest();
        return f == null ? installed : codeOf(f);
    }

    /** Новіша за вшиту сторінка або null (тоді показуємо вшиту). */
    InputStream open() throws IOException {
        File f = newest();
        return f == null ? null : new FileInputStream(f);
    }

    /** Взяти сторінку в ПК: url — http://ПК/api/page. Повертає її версію; підробку чи стару — відкидає. */
    long download(String url, String key) throws IOException, GeneralSecurityException {
        Uri u = Uri.parse(url);
        if (!"http".equals(u.getScheme()) || !"/api/page".equals(u.getPath()) || u.getQuery() != null) {
            throw new IOException("Некоректна адреса");
        }
        HttpURLConnection c = (HttpURLConnection) new URL(url).openConnection();
        c.setConnectTimeout(5000);
        c.setReadTimeout(20000);
        c.setUseCaches(false);
        c.setInstanceFollowRedirects(false);
        if (key != null && !key.isEmpty()) {
            c.setRequestProperty("X-Key", key);
        }
        c.setRequestProperty("X-Pult-App", context.getPackageName());
        try {
            int status = c.getResponseCode();
            if (status != 200) {
                throw new IOException(status == 401 ? "ключ не підходить" : "ПК відповів " + status);
            }
            long code;
            byte[] sig;
            try {
                code = Long.parseLong(String.valueOf(c.getHeaderField("X-Pult-Page")).trim());
                sig = Base64.decode(String.valueOf(c.getHeaderField("X-Pult-Sig")), Base64.DEFAULT);
            } catch (IllegalArgumentException e) { // зокрема NumberFormatException
                throw new IOException("ПК не надіслав підпису сторінки");
            }
            byte[] html = read(c.getInputStream());
            if (code <= code() || code > 999999999L) {
                throw new IOException("ця версія сторінки вже є");
            }
            verify(code, html, sig);
            save(code, html);
            return code;
        } finally {
            c.disconnect();
        }
    }

    private static byte[] read(InputStream in) throws IOException {
        try (InputStream input = in) {
            ByteArrayOutputStream out = new ByteArrayOutputStream();
            byte[] buf = new byte[64 * 1024];
            int n;
            while ((n = input.read(buf)) > 0) {
                if (out.size() + n > MAX_PAGE) {
                    throw new IOException("завелика сторінка");
                }
                out.write(buf, 0, n);
            }
            return out.toByteArray();
        }
    }

    private void verify(long code, byte[] html, byte[] sig) throws GeneralSecurityException {
        byte[] head = (PREFIX + code + "\n").getBytes(StandardCharsets.UTF_8);
        CertificateFactory certs = CertificateFactory.getInstance("X.509");
        for (Signature s : signers()) {
            try {
                PublicKey key = certs.generateCertificate(new ByteArrayInputStream(s.toByteArray())).getPublicKey();
                java.security.Signature v = java.security.Signature.getInstance("SHA256withRSA");
                v.initVerify(key);
                v.update(head);
                v.update(html);
                if (v.verify(sig)) {
                    return;
                }
            } catch (GeneralSecurityException ignored) {
                // не той ключ — пробуємо наступний сертифікат
            }
        }
        throw new GeneralSecurityException("сторінка з ПК не пройшла перевірку підпису");
    }

    /** Сертифікати, якими підписано встановлений застосунок. */
    @SuppressWarnings("deprecation")
    private Signature[] signers() throws GeneralSecurityException {
        try {
            PackageManager pm = context.getPackageManager();
            Signature[] found = null;
            if (Build.VERSION.SDK_INT >= 28) {
                SigningInfo info = pm.getPackageInfo(context.getPackageName(),
                        PackageManager.GET_SIGNING_CERTIFICATES).signingInfo;
                if (info != null) {
                    found = info.hasMultipleSigners() ? info.getApkContentsSigners()
                            : info.getSigningCertificateHistory();
                }
            } else {
                PackageInfo p = pm.getPackageInfo(context.getPackageName(), PackageManager.GET_SIGNATURES);
                found = p.signatures;
            }
            if (found != null && found.length > 0) {
                return found;
            }
        } catch (PackageManager.NameNotFoundException | RuntimeException ignored) {
            // нижче
        }
        throw new GeneralSecurityException("не вдалося прочитати підпис застосунку");
    }

    private synchronized void save(long code, byte[] html) throws IOException {
        if (!dir.isDirectory() && !dir.mkdirs()) {
            throw new IOException("не вдалося зберегти сторінку");
        }
        File tmp = new File(dir, code + ".tmp");
        try (FileOutputStream out = new FileOutputStream(tmp)) {
            out.write(html);
            out.getFD().sync();
        }
        File target = new File(dir, code + ".html");
        if (!tmp.renameTo(target)) { // сторінка з'являється цілою або ніяк
            tmp.delete();
            throw new IOException("не вдалося зберегти сторінку");
        }
        File[] files = dir.listFiles();
        if (files != null) {
            for (File f : files) {
                if (!f.equals(target)) {
                    f.delete(); // старіші; якщо котрусь саме читають, читання доведеться до кінця
                }
            }
        }
    }
}
