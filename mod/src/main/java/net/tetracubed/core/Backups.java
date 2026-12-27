package net.tetracubed.core;

import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import java.io.IOException;
import java.io.InputStream;
import java.io.UncheckedIOException;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.channels.Channels;
import java.nio.file.Files;
import java.nio.file.NoSuchFileException;
import java.nio.file.Path;
import java.time.Duration;
import java.util.ArrayList;
import java.util.Base64;
import java.util.Comparator;
import java.util.HashMap;
import java.util.HexFormat;
import java.util.List;
import java.util.Map;
import java.util.TreeMap;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.stream.Stream;
import net.fabricmc.fabric.api.event.lifecycle.v1.ServerLifecycleEvents;
import net.minecraft.server.MinecraftServer;
import net.minecraft.server.level.ServerLevel;
import net.minecraft.world.level.storage.LevelResource;

/**
 * On "backup": save, then upload the files that have changed since last time, using
 * links from the API. Each file is sent under the SHA-256 of its contents, so the
 * API can tell which it already has. Only the world and player lists are included:
 * config files can hold passwords and tokens.
 */
final class Backups {
    static final List<String> PLAYER_LISTS = List.of("whitelist.json", "ops.json", "banned-players.json");
    private static final int ATTEMPTS = 5;
    private static final int FULL_SPEED = 100_000; // mbps
    private static final int LINKS_AT_ONCE = 200;
    private static final int LINK_SECONDS = 5 * 60; // ask for no more links than can be used in this time

    private static final HttpClient HTTP = HttpClient.newBuilder()
            .version(HttpClient.Version.HTTP_1_1).connectTimeout(Duration.ofSeconds(20)).build();
    private static final AtomicBoolean running = new AtomicBoolean();
    private static volatile boolean stopping;

    static void register(ApiLink link) {
        ServerLifecycleEvents.SERVER_STOPPING.register(server -> stopping = true);
        link.onCommand("backup", (server, command) -> {
            if (stopping || !running.compareAndSet(false, true)) return;
            int mbps = command.get("upload_mbps").getAsInt();
            // Mods the API couldn't find to download anywhere, so this may be the only copy.
            List<String> jars = new ArrayList<>();
            if (command.has("jars")) command.getAsJsonArray("jars").forEach(jar -> jars.add(jar.getAsString()));
            Thread thread = new Thread(() -> run(server, link, mbps, jars), "tetracubed-backup");
            thread.setDaemon(true);
            thread.setPriority(Thread.MIN_PRIORITY);
            thread.start();
        });
    }

    private static void run(MinecraftServer server, ApiLink link, int mbps, List<String> jars) {
        try {
            sync(server, link, mbps, Map.of("shared", false), jars);
        } catch (Exception e) {
            if (!stopping) link.problem("backup failed: " + e.getMessage());
        } finally {
            running.set(false);
        }
    }

    /** Upload a shared world now that nobody is playing, at full speed. The reply has its version. */
    static JsonObject share(MinecraftServer server, ApiLink link, Map<String, Object> details) throws Exception {
        while (!running.compareAndSet(false, true)) Thread.sleep(200); // a normal backup, which gives up when stopping
        stopping = false;
        try {
            Map<String, Object> shared = new HashMap<>(details);
            shared.put("shared", true);
            return sync(server, link, FULL_SPEED, shared, List.of());
        } finally {
            running.set(false);
        }
    }

    /** What a backup holds, by the name each file is stored under. */
    static Map<String, Path> files(Path root, Path world) throws IOException {
        Map<String, Path> files = new TreeMap<>();
        try (Stream<Path> walk = Files.walk(world)) {
            walk.filter(Files::isRegularFile).filter(Backups::wanted).forEach(
                    file -> files.put("world/" + world.relativize(file).toString().replace('\\', '/'), file));
        } catch (UncheckedIOException e) {
            throw e.getCause();
        }
        for (String name : PLAYER_LISTS) {
            if (Files.exists(root.resolve(name))) files.put(name, root.resolve(name));
        }
        return files;
    }

    private static boolean wanted(Path file) {
        String name = file.getFileName().toString();
        return !name.equals("session.lock") // locked by the running server
                && !name.startsWith(Sharing.MARKER) // describes this copy, not the world
                // Distant Horizons' cache: huge, rebuilt automatically, and never safe to copy live.
                && !name.startsWith("DistantHorizons.sqlite");
    }

    // --- Sync -------------------------------------------------------------------

    private static JsonObject sync(MinecraftServer server, ApiLink link, int mbps, Map<String, Object> details,
            List<String> jars) throws Exception {
        Path root = server.getServerDirectory().toAbsolutePath().normalize();
        Path world = server.getWorldPath(LevelResource.ROOT).toAbsolutePath().normalize();
        Path copies = root.resolve("tetracubed-upload.tmp");
        deleteTree(copies); // left behind by a crash
        Map<String, Path> source = new HashMap<>(); // hash -> a file with those contents
        Map<String, Long> sizes = new HashMap<>();
        List<String> changed = new ArrayList<>();
        try {
            // Once the server has stopped, everything is already saved and nothing changes.
            List<ServerLevel> paused = server.isRunning() ? pauseSaving(server) : List.of();
            try {
                Map<String, Object> listed = new TreeMap<>();
                Map<String, Path> wanted = files(root, world);
                wanted.putAll(Mods.jars(jars));
                for (Map.Entry<String, Path> file : wanted.entrySet()) {
                    checkStopping();
                    try {
                        Hashes.Entry entry = Hashes.of(file.getValue());
                        listed.put(file.getKey(), List.of(entry.hash(), entry.size()));
                        source.put(entry.hash(), file.getValue());
                        sizes.put(entry.hash(), entry.size());
                    } catch (NoSuchFileException e) {
                        // A temporary file that has since gone. Saved world files don't disappear.
                    }
                }
                Hashes.save();
                JsonObject reply = link.post("/mod/backup/begin",
                        Map.of("files", listed, "shared", details.get("shared")));
                for (JsonElement hash : reply.getAsJsonArray("upload")) changed.add(hash.getAsString());

                if (!paused.isEmpty()) {
                    // Copy what's changed while it can't change again, then upload the copies.
                    long size = changed.stream().mapToLong(sizes::get).sum();
                    if (Files.getFileStore(root).getUsableSpace() < size + (1L << 30)) {
                        throw new IOException("not enough free disk space to copy what has changed");
                    }
                    Files.createDirectories(copies);
                    for (String hash : changed) {
                        checkStopping();
                        Files.copy(source.get(hash), copies.resolve(hash));
                        source.put(hash, copies.resolve(hash));
                    }
                }
            } finally {
                // If the server is stopping, Minecraft turns saving back on itself.
                if (!paused.isEmpty()) server.execute(() -> paused.forEach(level -> level.noSave = false));
            }

            long linkBytes = (long) (mbps * 1e6 / 8 * LINK_SECONDS);
            for (int next = 0; next < changed.size(); ) {
                List<String> batch = new ArrayList<>();
                for (long bytes = 0; next < changed.size() && batch.size() < LINKS_AT_ONCE
                        && (batch.isEmpty() || bytes + sizes.get(changed.get(next)) <= linkBytes); next++) {
                    batch.add(changed.get(next));
                    bytes += sizes.get(changed.get(next));
                }
                JsonObject links = links(link, batch);
                for (String hash : batch) {
                    upload(link, hash, source.get(hash), sizes.get(hash), links.get(hash).getAsString(), mbps);
                }
            }
            return link.post("/mod/backup/finish", details);
        } finally {
            deleteTree(copies);
        }
    }

    /** Same as /save-all flush then /save-off. Changes stay in memory meanwhile. */
    private static List<ServerLevel> pauseSaving(MinecraftServer server) throws Exception {
        List<ServerLevel> paused = new ArrayList<>();
        server.submit(() -> {
            server.saveEverything(true, true, true);
            for (ServerLevel level : server.getAllLevels()) {
                if (level.noSave) continue; // someone ran /save-off; leave it that way
                level.noSave = true;
                paused.add(level);
            }
        }).get();
        return paused;
    }

    private static JsonObject links(ApiLink link, List<String> hashes) throws IOException, InterruptedException {
        return link.post("/mod/backup/links", Map.of("hashes", hashes)).getAsJsonObject("links");
    }

    private static void upload(ApiLink link, String hash, Path file, long size, String url, int mbps)
            throws Exception {
        String checksum = Base64.getEncoder().encodeToString(HexFormat.of().parseHex(hash));
        for (int attempt = 1; ; attempt++) {
            checkStopping();
            try {
                HttpResponse<String> response = HTTP.send(
                        HttpRequest.newBuilder(URI.create(url))
                                .timeout(Duration.ofMinutes(14))
                                .header("x-amz-checksum-sha256", checksum) // storage refuses anything else
                                // Worlds can hold empty files, and a stream can't have no length.
                                .PUT(size == 0 ? HttpRequest.BodyPublishers.noBody()
                                        : HttpRequest.BodyPublishers.fromPublisher(
                                                HttpRequest.BodyPublishers.ofInputStream(() -> open(file, size, mbps)), size))
                                .build(),
                        HttpResponse.BodyHandlers.ofString());
                if (response.statusCode() == 200) return;
                throw new IOException("storage replied HTTP " + response.statusCode());
            } catch (IOException e) {
                checkStopping(); // give up now, while there's still time to tidy up
                if (attempt == ATTEMPTS) throw new IOException("upload kept failing (" + e.getMessage() + ")", e);
                Thread.sleep(Duration.ofSeconds(10L * attempt));
                url = links(link, List.of(hash)).get(hash).getAsString(); // a new link, as they expire
            }
        }
    }

    /** The file, read no faster than the upload limit so players don't lag. */
    private static InputStream open(Path path, long length, int mbps) {
        try {
            InputStream file = Channels.newInputStream(Files.newByteChannel(path));
            double bytesPerNano = mbps * 1e6 / 8 / 1e9;
            long start = System.nanoTime();
            return new InputStream() {
                private long sent;

                @Override
                public int read(byte[] buffer, int at, int count) throws IOException {
                    if (sent == length) return -1;
                    checkStopping();
                    long wait = (long) (sent / bytesPerNano) - (System.nanoTime() - start);
                    try {
                        if (wait > 0) Thread.sleep(Duration.ofNanos(wait));
                    } catch (InterruptedException e) {
                        throw new IOException("interrupted", e);
                    }
                    int read = file.read(buffer, at, (int) Math.min(count, length - sent));
                    if (read > 0) sent += read;
                    return read;
                }

                @Override
                public int read() throws IOException {
                    byte[] one = new byte[1];
                    return read(one, 0, 1) < 0 ? -1 : one[0] & 0xff;
                }

                @Override
                public void close() throws IOException {
                    file.close();
                }
            };
        } catch (IOException e) {
            throw new UncheckedIOException(e);
        }
    }

    private static void checkStopping() throws IOException {
        if (stopping) throw new IOException("the server is stopping");
    }

    static void deleteTree(Path folder) throws IOException {
        if (!Files.exists(folder)) return;
        try (Stream<Path> files = Files.walk(folder)) {
            for (Path file : files.sorted(Comparator.reverseOrder()).toList()) Files.delete(file);
        }
    }

    private Backups() {}
}
