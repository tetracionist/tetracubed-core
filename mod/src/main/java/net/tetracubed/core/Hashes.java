package net.tetracubed.core;

import com.google.gson.Gson;
import com.google.gson.JsonParseException;
import com.google.gson.reflect.TypeToken;
import java.io.IOException;
import java.io.InputStream;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.HashMap;
import java.util.HexFormat;
import java.util.Map;
import net.fabricmc.loader.api.FabricLoader;

/**
 * The SHA-256 of a file's contents, which is how the API tells whether it already
 * has that file. Remembered between runs, so only files that have changed are read.
 */
final class Hashes {
    record Entry(String hash, long size) {}

    private record Seen(long size, long modified, String hash) {}

    private static final Gson GSON = new Gson();
    private static final Path FILE = FabricLoader.getInstance().getConfigDir().resolve("tetracubed/hashes.json");
    /** A file changed this recently could change again without its time moving on. */
    private static final long SETTLED_MILLIS = 5_000;
    private static Map<String, Seen> seen;

    static synchronized Entry of(Path file) throws IOException {
        if (seen == null) seen = load();
        String key = file.toAbsolutePath().normalize().toString();
        long size = Files.size(file);
        long modified = Files.getLastModifiedTime(file).toMillis();
        Seen last = seen.get(key);
        if (last != null && last.size == size && last.modified == modified) return new Entry(last.hash, size);

        String hash = read(file);
        if (System.currentTimeMillis() - modified > SETTLED_MILLIS) seen.put(key, new Seen(size, modified, hash));
        else seen.remove(key);
        return new Entry(hash, size);
    }

    static String read(Path file) throws IOException {
        try (InputStream in = Files.newInputStream(file)) {
            MessageDigest digest = MessageDigest.getInstance("SHA-256");
            byte[] buffer = new byte[1 << 16];
            for (int count; (count = in.read(buffer)) > 0; ) digest.update(buffer, 0, count);
            return HexFormat.of().formatHex(digest.digest());
        } catch (NoSuchAlgorithmException e) {
            throw new IllegalStateException(e); // every Java has SHA-256
        }
    }

    /** Keep what was learned. Losing it only means reading the files again next time. */
    static synchronized void save() {
        if (seen == null) return;
        seen.keySet().removeIf(file -> !Files.exists(Path.of(file)));
        try {
            Files.createDirectories(FILE.getParent());
            Files.writeString(FILE, GSON.toJson(seen));
        } catch (IOException e) {
            // Read-only config folder.
        }
    }

    private static Map<String, Seen> load() {
        try {
            Map<String, Seen> read = GSON.fromJson(Files.readString(FILE), new TypeToken<Map<String, Seen>>() {}.getType());
            if (read != null) return new HashMap<>(read);
        } catch (IOException | JsonParseException e) {
            // First run, or unreadable.
        }
        return new HashMap<>();
    }

    private Hashes() {}
}
