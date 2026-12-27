package ua.pultpc.app;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;

/** Запит до пульта на ПК: лише http://…/api/…, з ключем. Відповідь — код і текст (не більше 1 МБ). */
final class PcHttp {
    static final int MAX_RESPONSE = 1 << 20;

    static final class Response {
        final int status;
        final String text;

        Response(int status, String text) {
            this.status = status;
            this.text = text;
        }
    }

    private PcHttp() {
    }

    /**
     * GET або POST (якщо є body). app — назва пакета застосунку: ПК відрізнить новий застосунок від старого.
     * Помилка мережі чи тайм-аут — IOException.
     */
    static Response request(String url, String key, String body, int timeoutMs, String app) throws IOException {
        URL u = new URL(url);
        String path = u.getPath();
        if (!"http".equals(u.getProtocol()) || path == null || !path.startsWith("/api/")) {
            throw new IOException("Некоректна адреса");
        }
        int timeout = Math.max(1000, Math.min(timeoutMs, 30000));
        HttpURLConnection c = (HttpURLConnection) u.openConnection();
        try {
            c.setConnectTimeout(Math.min(timeout, 5000));
            c.setReadTimeout(timeout);
            c.setUseCaches(false);
            c.setInstanceFollowRedirects(false);
            if (key != null && !key.isEmpty()) {
                c.setRequestProperty("X-Key", key);
            }
            if (app != null) {
                c.setRequestProperty("X-Pult-App", app);
            }
            if (body != null) {
                byte[] b = body.getBytes(StandardCharsets.UTF_8);
                c.setRequestMethod("POST");
                c.setDoOutput(true);
                c.setRequestProperty("Content-Type", "application/json");
                c.setFixedLengthStreamingMode(b.length);
                try (OutputStream out = c.getOutputStream()) {
                    out.write(b);
                }
            }
            int status = c.getResponseCode();
            InputStream in = status >= 400 ? c.getErrorStream() : c.getInputStream();
            return new Response(status, in == null ? "" : readAll(in));
            // при успіху з'єднання лишається відкритим для наступних натискань
        } catch (IOException | RuntimeException e) {
            c.disconnect();
            throw e;
        }
    }

    static String readAll(InputStream in) throws IOException {
        try (InputStream input = in) {
            ByteArrayOutputStream out = new ByteArrayOutputStream();
            byte[] buf = new byte[8192];
            int n;
            while ((n = input.read(buf)) > 0) {
                if (out.size() + n > MAX_RESPONSE) {
                    throw new IOException("Завелика відповідь");
                }
                out.write(buf, 0, n);
            }
            return new String(out.toByteArray(), StandardCharsets.UTF_8);
        }
    }
}
