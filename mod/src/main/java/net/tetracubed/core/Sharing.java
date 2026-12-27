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
import java.util.ArrayList;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Properties;
import java.util.TreeMap;
import java.util.stream.Stream;
import net.fabricmc.fabric.api.event.lifecycle.v1.ServerLifecycleEvents;
import net.fabricmc.loader.api.FabricLoader;
import net.minecraft.core.registries.BuiltInRegistries;
import net.minecraft.core.registries.Registries;
import net.minecraft.server.MinecraftServer;

/**
 * For a world that's hosted in two places, one at a time. Before Minecraft opens
 * the world, waits for the API to agree and downloads whatever has changed if this
 * copy is older. Once the world has closed, uploads it so the other side can open it.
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
    private static final int LINKS_AT_ONCE = 200;
    private static final int OFFLINE_SECONDS = 30; // then open without the API

    /** held: opened here and not uploaded since, so it may be the only up-to-date copy. */
    private record Marker(Integer version, boolean held) {}

    private static final Gson GSON = new Gson();
    private static final Path ROOT = FabricLoader.getInstance().getGameDir().toAbsolutePath().normalize();
    private static final Path SETTINGS = ROOT.resolve("server.properties");
    private static Path world = ROOT.resolve(settings().getProperty("level-name", "world")).normalize();
    private static volatile boolean ours; // the API knows we have it
    private static int untilClaim = RETRY_SECONDS;

    /** Called while the server is starting, before it reads its settings or opens the world. */
    static void register(ApiLink link) {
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
                    if (reply.has("download")) {
                        // An uploaded copy is safe in S3. Anything else may be the only one.
                        boolean keep = marker.version == null || marker.held;
                        install(link, keep, Config.SHARED_ON_ECS ? reply.get("whitelist").getAsBoolean() : null);
                    }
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

    /**
     * Build the newest world next to the current one, then swap them. Files that
     * haven't changed are copied from the current world; only the rest are downloaded.
     */
    static void install(ApiLink link, boolean keepOld, Boolean whitelist) throws IOException, InterruptedException {
        JsonObject wanted = link.post("/mod/world/files", Map.of()).getAsJsonObject("files");
        Path fresh = ROOT.resolve("tetracubed-world.tmp");
        Backups.deleteTree(fresh);
        try {
            Map<String, Path> have = new HashMap<>(); // hash -> a file with those contents
            if (Files.exists(world)) {
                for (Path file : Backups.files(ROOT, world).values()) have.put(Hashes.of(file).hash(), file);
                Hashes.save();
            }
            Map<String, Path> downloads = new LinkedHashMap<>(); // hash -> where to put it
            List<Path[]> duplicates = new ArrayList<>();         // {downloaded file, another file with the same contents}
            for (String name : wanted.keySet()) {
                if (name.startsWith("mods/")) continue; // a backup may hold mods. They're never installed from one
                String hash = wanted.getAsJsonArray(name).get(0).getAsString();
                Path file = fresh.resolve(name).normalize();
                if (!file.startsWith(fresh)) throw new IOException("unsafe path in the world: " + name);
                Files.createDirectories(file.getParent());
                if (have.containsKey(hash)) Files.copy(have.get(hash), file);
                else if (downloads.containsKey(hash)) duplicates.add(new Path[] {downloads.get(hash), file});
                else downloads.put(hash, file);
            }
            List<String> missing = List.copyOf(downloads.keySet());
            try (HttpClient http = HttpClient.newBuilder().connectTimeout(Duration.ofSeconds(20)).build()) {
                for (int from = 0; from < missing.size(); from += LINKS_AT_ONCE) {
                    List<String> batch = missing.subList(from, Math.min(missing.size(), from + LINKS_AT_ONCE));
                    JsonObject links = link.post("/mod/world/links", Map.of("hashes", batch)).getAsJsonObject("links");
                    for (String hash : batch) {
                        Path file = downloads.get(hash);
                        int status = http.send(HttpRequest.newBuilder(URI.create(links.get(hash).getAsString())).build(),
                                HttpResponse.BodyHandlers.ofFile(file)).statusCode();
                        if (status != 200) throw new IOException("storage replied HTTP " + status);
                        if (!Hashes.read(file).equals(hash)) throw new IOException("a downloaded file was damaged");
                    }
                }
            }
            for (Path[] duplicate : duplicates) Files.copy(duplicate[0], duplicate[1]);
            if (!Files.exists(fresh.resolve("world/level.dat"))) throw new IOException("the download isn't a world");

            if (Files.exists(world)) {
                Path old = ROOT.resolve(world.getFileName() + "-before-" + LocalDateTime.now()
                        .format(DateTimeFormatter.ofPattern("yyyy-MM-dd-HHmmss")));
                Files.move(world, old);
                Files.move(fresh.resolve("world"), world);
                if (!keepOld) Backups.deleteTree(old);
            } else {
                Files.move(fresh.resolve("world"), world);
            }
            // On ECS, so the same people can join as at home. Elsewhere the lists are left as they are.
            if (whitelist != null) copyPlayerLists(fresh, whitelist);
        } finally {
            Backups.deleteTree(fresh);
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

    // --- Closing ----------------------------------------------------------------

    /** Upload the world and let the other side have it. Returns once that's done, or has failed. */
    static void upload(MinecraftServer server, ApiLink link) {
        if (!marker().held) return; // already uploaded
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

    static void mark(Integer version, boolean held) throws IOException {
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

    private Sharing() {}
}
