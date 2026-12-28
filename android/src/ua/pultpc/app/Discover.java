package ua.pultpc.app;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.HttpURLConnection;
import java.net.Inet4Address;
import java.net.InetAddress;
import java.net.InterfaceAddress;
import java.net.NetworkInterface;
import java.net.SocketTimeoutException;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Collection;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;

/**
 * Пошук пультів у Wi-Fi, коли ПК не відповідає за збереженою адресою: роутер видав йому іншу. Так буває після
 * перезапуску роутера чи ПК, а на компі з двома системами Windows і Linux часто мають різні адреси.
 * <p>
 * Спершу — широкомовний UDP-запит, яким і ПК шукають один одного (відповідь: id, назва, система, порт; без ключа).
 * Ніхто знайомий не відповів (скажімо, роутер не пропускає широкомовні пакети) — перебір адрес підмережі
 * запитом /api/hello. Ключ береться зі збереженого ПК з тим самим id, тож чужий пульт нічого не отримає.
 */
final class Discover {
    static final int UDP_PORT = 8765;            // DISCOVERY_PORT у server.py
    static final int DEFAULT_PORT = 8765;        // порт пульта за замовчуванням
    static final byte[] MAGIC = "PCREMOTE?1".getBytes(StandardCharsets.US_ASCII);
    static final int UDP_MS = 900;
    static final int UDP_REPEAT_MS = 300;        // UDP може загубитись — питаємо ще раз
    static final int CONNECT_MS = 400;
    static final int READ_MS = 1500;
    static final int SCAN_MS = 6000;             // перебір довше не триває
    static final int THREADS = 64;

    static final class Peer {
        final String id;
        final String name;
        final String os;
        final String base;

        Peer(String id, String name, String os, String base) {
            this.id = id;
            this.name = name;
            this.os = os;
            this.base = base;
        }

        JSONObject json() {
            JSONObject o = new JSONObject();
            try {
                o.put("id", id).put("name", name).put("os", os).put("base", base);
            } catch (Exception ignored) {
                // рядки — завжди можна
            }
            return o;
        }
    }

    /** Що шукаємо: id збережених ПК і їхні адреси (з них — порти й підмережі). */
    static final class Known {
        final Set<String> ids = new LinkedHashSet<>();
        final Set<Integer> ports = new LinkedHashSet<>();
        final Set<String> hosts = new LinkedHashSet<>(); // IPv4 зі збережених адрес

        Known() {
            ports.add(DEFAULT_PORT);
        }

        void add(String id, String base) {
            if (id != null && !id.isEmpty()) {
                ids.add(id);
            }
            if (base == null || !base.startsWith("http://")) {
                return;
            }
            String hostPort = base.substring(7);
            int slash = hostPort.indexOf('/');
            if (slash >= 0) {
                hostPort = hostPort.substring(0, slash);
            }
            int colon = hostPort.lastIndexOf(':');
            String host = colon > 0 ? hostPort.substring(0, colon) : hostPort;
            if (colon > 0) {
                try {
                    int port = Integer.parseInt(hostPort.substring(colon + 1));
                    if (port > 0 && port < 65536) {
                        ports.add(port);
                    }
                } catch (NumberFormatException ignored) {
                    // без порту
                }
            }
            if (ipv4(host) != null) {
                hosts.add(host);
            }
        }

        /** [{id, base}, …] від сторінки чи зі збережених налаштувань. */
        static Known parse(String json) {
            Known k = new Known();
            try {
                JSONArray list = new JSONArray(json);
                for (int i = 0; i < list.length(); i++) {
                    JSONObject o = list.optJSONObject(i);
                    if (o != null) {
                        k.add(o.optString("id", ""), o.optString("base", ""));
                    }
                }
            } catch (Exception ignored) {
                // порожньо — шукаємо будь-які пульти
            }
            return k;
        }
    }

    private Discover() {
    }

    /** Усі пульти, що відповіли; знайомі (за id) — першими. */
    static List<Peer> find(Known known) {
        List<Lan> lans = lans();
        List<InetAddress> targets = new ArrayList<>();
        for (Lan lan : lans) {
            targets.add(lan.broadcast);
        }
        InetAddress all = ipv4("255.255.255.255");
        if (all != null) {
            targets.add(all);
        }
        Map<String, Peer> found = new LinkedHashMap<>();
        for (Peer p : udp(targets, UDP_PORT, UDP_MS)) {
            found.put(p.id, p);
        }
        if (!anyKnown(found, known)) {
            for (Peer p : scan(hostsToScan(lans, known), known.ports, SCAN_MS)) {
                if (!found.containsKey(p.id)) {
                    found.put(p.id, p);
                }
            }
        }
        List<Peer> out = new ArrayList<>();
        for (Peer p : found.values()) {
            if (known.ids.contains(p.id)) {
                out.add(p);
            }
        }
        for (Peer p : found.values()) {
            if (!known.ids.contains(p.id)) {
                out.add(p);
            }
        }
        return out;
    }

    static JSONArray toJson(List<Peer> peers) {
        JSONArray a = new JSONArray();
        for (Peer p : peers) {
            a.put(p.json());
        }
        return a;
    }

    private static boolean anyKnown(Map<String, Peer> found, Known known) {
        for (String id : found.keySet()) {
            if (known.ids.contains(id)) {
                return true;
            }
        }
        return false;
    }

    // ---------------------------------------------------------------- UDP

    /** Широкомовний запит на targets; відповіді збираємо ms мілісекунд. */
    static List<Peer> udp(List<InetAddress> targets, int port, int ms) {
        Map<String, Peer> found = new LinkedHashMap<>();
        try (DatagramSocket sock = new DatagramSocket()) {
            sock.setBroadcast(true);
            sock.setSoTimeout(100);
            send(sock, targets, port);
            long start = System.currentTimeMillis();
            boolean repeated = false;
            byte[] buf = new byte[1024];
            while (true) {
                long now = System.currentTimeMillis();
                if (now - start >= ms) {
                    break;
                }
                if (!repeated && now - start >= UDP_REPEAT_MS) {
                    send(sock, targets, port);
                    repeated = true;
                }
                DatagramPacket packet = new DatagramPacket(buf, buf.length);
                try {
                    sock.receive(packet);
                } catch (SocketTimeoutException e) {
                    continue;
                }
                String text = new String(packet.getData(), 0, packet.getLength(), StandardCharsets.UTF_8);
                Peer p = peer(text, packet.getAddress());
                if (p != null && !found.containsKey(p.id)) {
                    found.put(p.id, p);
                }
            }
        } catch (IOException | RuntimeException ignored) {
            // немає мережі
        }
        return new ArrayList<>(found.values());
    }

    private static void send(DatagramSocket sock, List<InetAddress> targets, int port) {
        for (InetAddress to : targets) {
            try {
                sock.send(new DatagramPacket(MAGIC, MAGIC.length, to, port));
            } catch (IOException | RuntimeException ignored) {
                // ця мережа не пускає — інші спробуємо
            }
        }
    }

    // ---------------------------------------------------------------- перебір адрес

    /** Адреси, які перебрати: /24 навколо своєї адреси в Wi-Fi і навколо збережених адрес ПК. */
    static List<InetAddress> hostsToScan(List<Lan> lans, Known known) {
        Set<Integer> nets = new LinkedHashSet<>();
        Set<Integer> own = new LinkedHashSet<>();
        for (Lan lan : lans) {
            int ip = toInt(lan.own);
            own.add(ip);
            nets.add(ip & 0xFFFFFF00);
        }
        for (String h : known.hosts) {
            InetAddress a = ipv4(h);
            if (a != null && a.isSiteLocalAddress()) {
                nets.add(toInt(a) & 0xFFFFFF00);
            }
        }
        List<InetAddress> out = new ArrayList<>();
        for (int net : nets) {
            for (int i = 1; i < 255; i++) {
                int ip = net | i;
                if (!own.contains(ip)) {
                    out.add(fromInt(ip));
                }
            }
        }
        return out;
    }

    /** /api/hello на кожній адресі й порту, паралельно; не довше ms. */
    static List<Peer> scan(List<InetAddress> hosts, Collection<Integer> ports, int ms) {
        final Map<String, Peer> found = Collections.synchronizedMap(new LinkedHashMap<>());
        if (hosts.isEmpty()) {
            return new ArrayList<>();
        }
        ExecutorService pool = Executors.newFixedThreadPool(Math.min(THREADS, hosts.size() * ports.size()));
        try {
            for (final InetAddress host : hosts) {
                for (final int port : ports) {
                    pool.execute(() -> {
                        Peer p = hello(host, port);
                        if (p != null) {
                            synchronized (found) {
                                if (!found.containsKey(p.id)) {
                                    found.put(p.id, p);
                                }
                            }
                        }
                    });
                }
            }
            pool.shutdown();
            pool.awaitTermination(ms, TimeUnit.MILLISECONDS);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        } finally {
            pool.shutdownNow();
        }
        synchronized (found) {
            return new ArrayList<>(found.values());
        }
    }

    static Peer hello(InetAddress host, int port) {
        HttpURLConnection c = null;
        try {
            c = (HttpURLConnection) new URL("http", host.getHostAddress(), port, "/api/hello").openConnection();
            c.setConnectTimeout(CONNECT_MS);
            c.setReadTimeout(READ_MS);
            c.setUseCaches(false);
            c.setInstanceFollowRedirects(false);
            c.setRequestProperty("Connection", "close");
            if (c.getResponseCode() != 200) {
                return null;
            }
            try (InputStream in = c.getInputStream()) {
                ByteArrayOutputStream buf = new ByteArrayOutputStream();
                byte[] chunk = new byte[1024];
                int n;
                while ((n = in.read(chunk)) > 0 && buf.size() < 8192) {
                    buf.write(chunk, 0, n);
                }
                Peer p = peer(buf.toString("UTF-8"), host);
                // пульт міг назвати інший порт (скажімо, за переадресацією) — відповів же цей
                return p == null ? null : new Peer(p.id, p.name, p.os, "http://" + host.getHostAddress() + ":" + port);
            }
        } catch (IOException | RuntimeException e) {
            return null;
        } finally {
            if (c != null) {
                c.disconnect();
            }
        }
    }

    // ---------------------------------------------------------------- допоміжне

    /** Відповідь пульта {id, name, os, port} → Peer; null — це не пульт. */
    static Peer peer(String text, InetAddress from) {
        try {
            JSONObject o = new JSONObject(text);
            String id = o.optString("id", "");
            int port = o.optInt("port", 0);
            if (id.isEmpty() || id.length() > 16 || port <= 0 || port > 65535 || !(from instanceof Inet4Address)) {
                return null;
            }
            String name = o.optString("name", "");
            String os = o.optString("os", "");
            return new Peer(id, name.length() > 40 ? name.substring(0, 40) : name,
                    os.length() > 10 ? os.substring(0, 10) : os, "http://" + from.getHostAddress() + ":" + port);
        } catch (Exception e) {
            return null;
        }
    }

    /** Мережа Wi-Fi (чи Ethernet) телефона: своя адреса й широкомовна адреса підмережі. */
    static final class Lan {
        final Inet4Address own;
        final InetAddress broadcast;

        Lan(Inet4Address own, InetAddress broadcast) {
            this.own = own;
            this.broadcast = broadcast;
        }
    }

    static List<Lan> lans() {
        List<Lan> out = new ArrayList<>();
        try {
            for (NetworkInterface ni : Collections.list(NetworkInterface.getNetworkInterfaces())) {
                if (!ni.isUp() || ni.isLoopback() || ni.isPointToPoint() || ni.isVirtual()) {
                    continue;
                }
                for (InterfaceAddress a : ni.getInterfaceAddresses()) {
                    InetAddress ip = a.getAddress();
                    // мобільний інтернет і VPN без широкомовної адреси; ПК вдома — лише за приватною адресою
                    if (!(ip instanceof Inet4Address) || !ip.isSiteLocalAddress() || a.getBroadcast() == null) {
                        continue;
                    }
                    short prefix = a.getNetworkPrefixLength();
                    if (prefix < 8 || prefix > 30) {
                        continue;
                    }
                    out.add(new Lan((Inet4Address) ip, a.getBroadcast()));
                }
            }
        } catch (Exception ignored) {
            // список мереж недоступний — лишаються збережені адреси
        }
        return out;
    }

    /** Лише IPv4-адреса цифрами (без звертання до DNS); інакше null. */
    static InetAddress ipv4(String s) {
        if (s == null || !s.matches("\\d{1,3}(\\.\\d{1,3}){3}")) {
            return null;
        }
        try {
            String[] p = s.split("\\.");
            byte[] b = new byte[4];
            for (int i = 0; i < 4; i++) {
                int v = Integer.parseInt(p[i]);
                if (v > 255) {
                    return null;
                }
                b[i] = (byte) v;
            }
            return InetAddress.getByAddress(b);
        } catch (IOException | NumberFormatException e) {
            return null;
        }
    }

    static int toInt(InetAddress a) {
        byte[] b = a.getAddress();
        return ((b[0] & 0xFF) << 24) | ((b[1] & 0xFF) << 16) | ((b[2] & 0xFF) << 8) | (b[3] & 0xFF);
    }

    static InetAddress fromInt(int ip) {
        try {
            return InetAddress.getByAddress(new byte[]{(byte) (ip >>> 24), (byte) (ip >>> 16), (byte) (ip >>> 8), (byte) ip});
        } catch (IOException e) {
            throw new IllegalStateException(e);
        }
    }
}
