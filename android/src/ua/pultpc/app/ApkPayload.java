package ua.pultpc.app;

import java.io.File;
import java.io.IOException;
import java.io.RandomAccessFile;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.nio.charset.StandardCharsets;

/**
 * Дані, які ПК вшив у цей APK під час завантаження (адреса й ключ пульта, JSON).
 *
 * Вони лежать в «APK Signing Block» як пара з ID {@link #PULT_ID}: підпис APK її не покриває,
 * тож ПК додає її, не перепідписуючи застосунок (див. apkpatch.py). Лише java.io, без Android:
 * цей клас перевіряється й на звичайному комп'ютері.
 */
public final class ApkPayload {
    public static final int PULT_ID = 0x50554C54; // "PULT"
    private static final String MAGIC = "APK Sig Block 42";
    private static final int MAX_BLOCK = 16 * 1024 * 1024;

    private ApkPayload() {
    }

    /** Вміст пари з указаним ID або null, якщо її немає чи файл не схожий на підписаний APK. */
    public static byte[] read(File apk, int id) throws IOException {
        try (RandomAccessFile f = new RandomAccessFile(apk, "r")) {
            long length = f.length();
            int tail = (int) Math.min(length, 22 + 0xFFFF);
            byte[] buf = new byte[tail];
            f.seek(length - tail);
            f.readFully(buf);
            int eocd = -1;
            for (int i = tail - 22; i >= 0; i--) {
                if (buf[i] == 0x50 && buf[i + 1] == 0x4b && buf[i + 2] == 0x05 && buf[i + 3] == 0x06
                        && i + 22 + u16(buf, i + 20) == tail) {
                    eocd = i;
                    break;
                }
            }
            if (eocd < 0) {
                return null;
            }
            long cdOffset = u32(buf, eocd + 16);
            if (cdOffset < 32 || cdOffset > length) {
                return null;
            }
            byte[] footer = new byte[24];
            f.seek(cdOffset - 24);
            f.readFully(footer);
            if (!MAGIC.equals(new String(footer, 8, 16, StandardCharsets.US_ASCII))) {
                return null;
            }
            long size = ByteBuffer.wrap(footer, 0, 8).order(ByteOrder.LITTLE_ENDIAN).getLong();
            if (size < 24 || size > MAX_BLOCK || size > cdOffset - 8) {
                return null;
            }
            byte[] pairs = new byte[(int) size - 24];
            f.seek(cdOffset - size - 8 + 8);
            f.readFully(pairs);
            ByteBuffer b = ByteBuffer.wrap(pairs).order(ByteOrder.LITTLE_ENDIAN);
            while (b.remaining() >= 12) {
                long n = b.getLong();
                if (n < 4 || n > b.remaining()) {
                    return null;
                }
                int pairId = b.getInt();
                if (pairId == id) {
                    byte[] value = new byte[(int) n - 4];
                    b.get(value);
                    return value;
                }
                b.position(b.position() + (int) n - 4);
            }
            return null;
        }
    }

    private static int u16(byte[] b, int at) {
        return (b[at] & 0xff) | (b[at + 1] & 0xff) << 8;
    }

    private static long u32(byte[] b, int at) {
        return ((long) u16(b, at + 2) << 16) | u16(b, at);
    }

    /** Перевірка на комп'ютері: java ApkPayload файл.apk */
    public static void main(String[] args) throws IOException {
        byte[] v = read(new File(args[0]), PULT_ID);
        System.out.println(v == null ? "немає даних" : new String(v, StandardCharsets.UTF_8));
    }
}
