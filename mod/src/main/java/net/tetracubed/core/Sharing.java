package net.tetracubed.core;

import com.google.gson.Gson;
import com.google.gson.JsonObject;
import com.google.gson.JsonParseException;
import java.io.IOException;
import java.io.InputStream;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.StandardCopyOption;
import java.time.Duration;
import java.time.LocalDateTime;
import java.time.format.DateTimeFormatter;
import java.util.Comparator;
import java.util.List;
import java.util.Map;
import java.util.Properties;
import java.util.TreeMap;
import java.util.stream.Stream;
import java.util.zip.ZipEntry;
import java.util.zip.ZipInputStream;
import net.fabricmc.fabric.api.event.lifecycle.v1.ServerLifecycleEvents;
import net.fabricmc.loader.api.FabricLoader;
import net.minecraft.core.registries.BuiltInRegistries;
import net.minecraft.core.registries.Registries;
import net.minecraft.server.MinecraftServer;

/**
 * For a world that's hosted in two places, one at a time. Before Minecraft opens
 * the world, waits for the API to agree and downloads the newest copy if this one
 * is older. Once the world has closed, uploads it so the other side can open it.
 *
 * Off unless "sharing" is turned on. A world that might have unshared changes is
 * never deleted, only moved aside.
 *
 * If the API is offline, the world opens at home anyway after a short wait, and
 * the API is told once it's back.
 */
final class Sharing {
    /** Kept inside the world folder, so it always describes the copy it's in. */
    static final String MARKER = "tetracubed.json";
    private static final int RETRY_SECONDS = 10;
    private static final int OFFLINE_SECONDS = 30; // then open without the API

    /** held: opened here and not uploaded since, so it may be the only up-to-date copy. */
    private record Marker(Integer version, boolean held) {}

    private static final Gson GSON = new Gson();
    private static final Path ROOT = FabricLoader.getInstance().getGameDir().toAbsolutePath().normalize();
    private static final Path SETTINGS = ROOT.resolve("server.properties");
    private static Path world;
    private static volatile boolean ours; // the API knows we have it
    private static int untilClaim = RETRY_SECONDS;

    /** Called while the server is starting, before it reads its settings or opens the world. */
    static void register(ApiLink link) {
        world = ROOT.resolve(settings().getProperty("level-name", "world")).normalize();
        try {
            waitUntilOurs(link);
        } catch (InterruptedException e) {
            throw new IllegalStateException("stopped while waiting to open the world", e);
        }
        link.everySecond(server -> {
            if (ours || --untilClaim > 0) return;
            untilClaim = RETRY_SECONDS;
            link.later(() -> claim(link));
        });
        // After Minecraft's final save. On ECS it has normally been uploaded by now (see SafeStop).
        ServerLifecycleEvents.SERVER_STOPPED.register(server -> upload(server, link));
    }

    // --- Opening ----------------------------------------------------------------

    private static void waitUntilOurs(ApiLink link) throws InterruptedException {
        long offlineSince = System.nanoTime();
        String problem = "";
        for (boolean told = false; ; Thread.sleep(Duration.ofSeconds(RETRY_SECONDS))) {
            Marker marker = marker();
            JsonObject reply = null;
            try {
                reply = link.post("/mod/world/open", about(marker, false, problem));
                offlineSince = System.nanoTime();
                problem = "";
                if (reply.get("open").getAsBoolean()) {
                    if (reply.has("download")) install(reply, marker);
                    mark(reply.get("version").getAsInt(), true);
                    ours = true;
                    return;
                }
            } catch (IOException | RuntimeException e) {
                if (reply != null) {
                    problem = "getting the newest world failed: " + e; // it's ours, but this copy is old
                } else if (marker.held || !Config.SHARED_ON_ECS
                        && System.nanoTime() - offlineSince > OFFLINE_SECONDS * 1_000_000_000L) {
                    tryMark(marker.version);
                    return;
                }
            }
            // The one line we do show, or the server would seem to have frozen.
            if (!told) TetracubedCore.LOG.info("Waiting for the newest copy of the world");
            told = true;
        }
    }

    /** The world was opened while the API was offline. See if it can count as ours after all. */
    private static void claim(ApiLink link) {
        try {
            ours = link.post("/mod/world/open", about(marker(), true, "")).get("open").getAsBoolean();
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        } catch (IOException | RuntimeException e) {
            // Still offline.
        }
    }

    private static Map<String, Object> about(Marker marker, boolean running, String problem) {
        Map<String, Object> about = new TreeMap<>(Map.of(
                "held", marker.held,
                "running", running,
                "problem", problem.substring(0, Math.min(500, problem.length())),
                "minecraft", minecraft(),
                "mods", FabricLoader.getInstance().getAllMods().stream().map(mod -> mod.getMetadata().getId()).toList()));
        if (marker.version != null) about.put("version", marker.version);
        return about;
    }

    private static void install(JsonObject reply, Marker marker) throws IOException, InterruptedException {
        Path zip = ROOT.resolve("tetracubed-world.zip.tmp");
        Path unpacked = ROOT.resolve("tetracubed-world.tmp");
        delete(unpacked);
        try {
            try (HttpClient http = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(20)).build()) {
                int status = http.send(HttpRequest.newBuilder(URI.create(reply.get("download").getAsString())).build(),
                        HttpResponse.BodyHandlers.ofFile(zip)).statusCode();
                if (status != 200) throw new IOException("storage replied HTTP " + status);
            }
            unzip(zip, unpacked);
            if (!Files.exists(unpacked.resolve("world/level.dat"))) throw new IOException("the download isn't a world");

            if (Files.exists(world)) {
                Path old = ROOT.resolve(world.getFileName() + "-before-" + LocalDateTime.now()
                        .format(DateTimeFormatter.ofPattern("yyyy-MM-dd-HHmmss")));
                Files.move(world, old);
                Files.move(unpacked.resolve("world"), world);
                // An uploaded copy is safe in S3. Anything else may be the only one.
                if (marker.version != null && !marker.held) delete(old);
            } else {
                Files.move(unpacked.resolve("world"), world);
            }
            if (Config.SHARED_ON_ECS) copyPlayerLists(unpacked, reply.get("whitelist").getAsBoolean());
        } finally {
            Files.deleteIfExists(zip);
            delete(unpacked);
        }
    }

    /** So the same people can join on ECS as at home. Not ops: those are set per server. */
    private static void copyPlayerLists(Path from, boolean whitelist) throws IOException {
        for (String name : List.of("whitelist.json", "banned-players.json")) {
            if (Files.exists(from.resolve(name))) {
                Files.move(from.resolve(name), ROOT.resolve(name), StandardCopyOption.REPLACE_EXISTING);
            }
        }
        String text = Files.exists(SETTINGS) ? Files.readString(SETTINGS) : "";
        Files.writeString(SETTINGS, text.replaceAll("(?m)^white-list=.*\\R?", "").stripTrailing()
                + "\nwhite-list=" + whitelist + "\n");
    }

    private static void unzip(Path zip, Path folder) throws IOException {
        try (ZipInputStream in = new ZipInputStream(Files.newInputStream(zip))) {
            for (ZipEntry entry; (entry = in.getNextEntry()) != null; ) {
                Path file = folder.resolve(entry.getName()).normalize();
                if (!file.startsWith(folder)) throw new IOException("unsafe path in the download: " + entry.getName());
                if (entry.isDirectory()) continue;
                Files.createDirectories(file.getParent());
                Files.copy(in, file);
            }
        }
    }

    // --- Closing ----------------------------------------------------------------

    /** Upload the world and let the other side have it. Returns once that's done, or has failed. */
    static void upload(MinecraftServer server, ApiLink link) {
        if (world == null || !marker().held) return; // not sharing, or already uploaded
        if (!ours) claim(link);
        // Offline, or played in two places. It stays marked as held, so it's never overwritten.
        if (!ours) return;
        try {
            JsonObject reply = Backups.share(server, link, Map.of(
                    "minecraft", minecraft(),
                    "content", content(server),
                    "whitelist", Boolean.parseBoolean(settings().getProperty("white-list"))));
            mark(reply.get("version").getAsInt(), false);
        } catch (Exception e) {
            // Still marked as held, so the API won't let anyone else open an older copy.
            link.problem("uploading the shared world failed. Start and stop that server to retry. " + e);
        }
    }

    /** Mods that add blocks, items, creatures or biomes. Opening the world without them would delete things. */
    private static List<String> content(MinecraftServer server) {
        return Stream.of(BuiltInRegistries.BLOCK, BuiltInRegistries.ITEM, BuiltInRegistries.ENTITY_TYPE,
                        server.registryAccess().lookupOrThrow(Registries.BIOME))
                .flatMap(registry -> registry.keySet().stream()).map(id -> id.getNamespace()).distinct()
                .filter(name -> !name.equals("minecraft") && FabricLoader.getInstance().isModLoaded(name)).sorted().toList();
    }

    // --- Helpers ----------------------------------------------------------------

    private static String minecraft() {
        return FabricLoader.getInstance().getModContainer("minecraft").orElseThrow()
                .getMetadata().getVersion().getFriendlyString();
    }

    private static Properties settings() {
        Properties settings = new Properties();
        try (InputStream in = Files.newInputStream(SETTINGS)) {
            settings.load(in);
        } catch (IOException e) {
            // First start: Minecraft hasn't written it yet.
        }
        return settings;
    }

    private static Marker marker() {
        try {
            Marker marker = GSON.fromJson(Files.readString(world.resolve(MARKER)), Marker.class);
            if (marker != null) return marker;
        } catch (IOException | JsonParseException e) {
            // Never shared, or unreadable: treat it as a copy nobody else has.
        }
        return new Marker(null, false);
    }

    private static void mark(Integer version, boolean held) throws IOException {
        Files.createDirectories(world);
        Path next = world.resolve(MARKER + ".tmp");
        Files.writeString(next, GSON.toJson(new Marker(version, held)));
        Files.move(next, world.resolve(MARKER), StandardCopyOption.REPLACE_EXISTING, StandardCopyOption.ATOMIC_MOVE);
    }

    /** Remember that this copy has been played. If the disk won't let us, Minecraft will have worse problems. */
    private static void tryMark(Integer version) {
        try {
            mark(version, true);
        } catch (IOException e) {
            // The API then treats it as a copy nobody else has, and keeps it.
        }
    }

    private static void delete(Path folder) throws IOException {
        if (!Files.exists(folder)) return;
        try (Stream<Path> files = Files.walk(folder)) {
            for (Path file : files.sorted(Comparator.reverseOrder()).toList()) Files.delete(file);
        }
    }

    private Sharing() {}
}
