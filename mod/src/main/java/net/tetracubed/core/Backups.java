package net.tetracubed.core;

import com.google.gson.JsonObject;
import java.io.IOException;
import java.io.InputStream;
import java.io.UncheckedIOException;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.channels.Channels;
import java.nio.channels.FileChannel;
import java.nio.file.Files;
import java.nio.file.NoSuchFileException;
import java.nio.file.Path;
import java.time.Duration;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.stream.Stream;
import java.util.zip.Deflater;
import java.util.zip.ZipEntry;
import java.util.zip.ZipOutputStream;
import net.fabricmc.fabric.api.event.lifecycle.v1.ServerLifecycleEvents;
import net.minecraft.server.MinecraftServer;
import net.minecraft.server.level.ServerLevel;
import net.minecraft.world.level.storage.LevelResource;

/**
 * On "backup": save, pause saving while the world is zipped, then upload the zip
 * in parts using links from the API. Only the world and player lists are included:
 * config files can hold passwords and tokens.
 */
final class Backups {
    private static final List<String> PLAYER_LISTS = List.of("whitelist.json", "ops.json", "banned-players.json");
    private static final int ATTEMPTS = 5;

    private static final HttpClient HTTP = HttpClient.newBuilder()
            .version(HttpClient.Version.HTTP_1_1).connectTimeout(Duration.ofSeconds(20)).build();
    private static final AtomicBoolean running = new AtomicBoolean();
    private static volatile boolean stopping;

    static void register(ApiLink link) {
        ServerLifecycleEvents.SERVER_STOPPING.register(server -> stopping = true);
        link.onCommand("backup", (server, command) -> {
            if (stopping || !running.compareAndSet(false, true)) return;
            int mbps = command.get("upload_mbps").getAsInt();
            Thread thread = new Thread(() -> run(server, link, mbps), "tetracubed-backup");
            thread.setDaemon(true);
            thread.setPriority(Thread.MIN_PRIORITY);
            thread.start();
        });
    }

    private static void run(MinecraftServer server, ApiLink link, int mbps) {
        Path zip = server.getServerDirectory().resolve("tetracubed-backup.zip.tmp");
        try {
            TetracubedCore.LOG.info("Backup started");
            zipWorld(server, zip);
            TetracubedCore.LOG.info("Uploading backup ({} MB)", Files.size(zip) >> 20);
            upload(link, zip, mbps);
            TetracubedCore.LOG.info("Backup finished");
        } catch (Exception e) {
            if (stopping) {
                TetracubedCore.LOG.info("Backup cancelled: the server is stopping");
            } else {
                TetracubedCore.LOG.error("Backup failed", e);
                link.event("backup_failed", "⚠️ Backup failed: " + e.getMessage());
            }
        } finally {
            try {
                Files.deleteIfExists(zip);
            } catch (IOException e) {
                TetracubedCore.LOG.warn("Couldn't delete {}", zip);
            }
            running.set(false);
        }
    }

    // --- Snapshot ---------------------------------------------------------------

    private static void zipWorld(MinecraftServer server, Path zip) throws Exception {
        Path root = server.getServerDirectory().toAbsolutePath().normalize();
        Path world = server.getWorldPath(LevelResource.ROOT).toAbsolutePath().normalize();
        Files.deleteIfExists(zip); // left behind by a crash
        List<Path> files = files(world);
        long size = 0;
        for (Path file : files) size += file.toFile().length();
        if (Files.getFileStore(root).getUsableSpace() < size + (1L << 30)) {
            throw new IOException("not enough free disk space for a copy of the world");
        }

        // Same as /save-all flush then /save-off. Changes stay in memory meanwhile.
        List<ServerLevel> paused = new ArrayList<>();
        server.submit(() -> {
            server.saveEverything(true, true, true);
            for (ServerLevel level : server.getAllLevels()) {
                if (level.noSave) continue; // someone ran /save-off; leave it that way
                level.noSave = true;
                paused.add(level);
            }
        }).get();
        try (ZipOutputStream out = new ZipOutputStream(Files.newOutputStream(zip))) {
            out.setLevel(Deflater.BEST_SPEED); // region files are already compressed
            for (Path file : files(world)) add(out, file, "world/" + world.relativize(file).toString().replace('\\', '/'));
            for (String name : PLAYER_LISTS) {
                if (Files.exists(root.resolve(name))) add(out, root.resolve(name), name);
            }
        } finally {
            // If the server is stopping, Minecraft turns saving back on itself.
            server.execute(() -> paused.forEach(level -> level.noSave = false));
        }
        checkStopping(); // the final save may have changed files under us
    }

    private static List<Path> files(Path world) throws IOException {
        try (Stream<Path> walk = Files.walk(world)) {
            return walk.filter(Files::isRegularFile).filter(Backups::wanted).toList();
        } catch (UncheckedIOException e) {
            throw e.getCause();
        }
    }

    private static boolean wanted(Path file) {
        String name = file.getFileName().toString();
        return !name.equals("session.lock") // locked by the running server
                // Distant Horizons' cache: huge, rebuilt automatically, and never safe to copy live.
                && !name.startsWith("DistantHorizons.sqlite");
    }

    private static void add(ZipOutputStream out, Path file, String name) throws IOException {
        checkStopping();
        try (InputStream in = Files.newInputStream(file)) {
            out.putNextEntry(new ZipEntry(name));
            in.transferTo(out);
            out.closeEntry();
        } catch (NoSuchFileException e) {
            // A temporary file that has since gone. Saved world files don't disappear.
        }
    }

    private static void checkStopping() throws IOException {
        if (stopping) throw new IOException("the server is stopping");
    }

    // --- Upload -----------------------------------------------------------------

    private static void upload(ApiLink link, Path zip, int mbps) throws Exception {
        long size = Files.size(zip);
        long partSize = link.post("/mod/backup/begin", Map.of("size", size)).get("part_size").getAsLong();
        List<String> etags = new ArrayList<>();
        for (long offset = 0; offset < size; offset += partSize) {
            etags.add(uploadPart(link, zip, etags.size() + 1, offset, Math.min(partSize, size - offset), mbps));
        }
        link.post("/mod/backup/finish", Map.of("etags", etags));
    }

    private static String uploadPart(ApiLink link, Path zip, int number, long offset, long length, int mbps)
            throws Exception {
        for (int attempt = 1; ; attempt++) {
            checkStopping();
            try {
                // A new link each time, as they expire.
                JsonObject reply = link.post("/mod/backup/part", Map.of("number", number));
                HttpResponse<String> response = HTTP.send(
                        HttpRequest.newBuilder(URI.create(reply.get("url").getAsString()))
                                .timeout(Duration.ofMinutes(14))
                                .PUT(HttpRequest.BodyPublishers.fromPublisher(
                                        HttpRequest.BodyPublishers.ofInputStream(() -> open(zip, offset, length, mbps)),
                                        length))
                                .build(),
                        HttpResponse.BodyHandlers.ofString());
                if (response.statusCode() != 200) throw new IOException("storage replied HTTP " + response.statusCode());
                return response.headers().firstValue("ETag").orElseThrow(() -> new IOException("storage sent no ETag"));
            } catch (IOException e) {
                checkStopping(); // give up now, while there's still time to delete the zip
                if (attempt == ATTEMPTS) throw new IOException("upload kept failing (" + e.getMessage() + ")", e);
                TetracubedCore.LOG.warn("Backup part {} failed, retrying: {}", number, e.toString());
                Thread.sleep(Duration.ofSeconds(10L * attempt));
            }
        }
    }

    /** One part of the file, read no faster than the upload limit so players don't lag. */
    private static InputStream open(Path zip, long offset, long length, int mbps) {
        try {
            FileChannel channel = FileChannel.open(zip);
            channel.position(offset);
            InputStream file = Channels.newInputStream(channel);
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

    private Backups() {}
}
