package net.tetracubed.core;

import com.google.gson.JsonObject;
import java.io.IOException;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.StandardCopyOption;
import java.time.Duration;
import java.util.Arrays;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import java.util.stream.Stream;
import net.fabricmc.loader.api.FabricLoader;

/**
 * On "update": download a newer version of this mod next to the running one. Fabric
 * loads the newest when the server next starts, and that one then removes the rest.
 * Nothing is swapped while running, which Windows wouldn't allow anyway.
 *
 * On unless "updates" is turned off. Only ever downloads from this project's
 * releases, and only keeps a file that matches the SHA-256 the API gave.
 */
final class Updates {
    private static final String RELEASES = System.getProperty("tetracubed.updates.from", // changed only by the tests
            "https://github.com/tetracionist/tetracubed-core/releases/download/");
    private static final Pattern JAR = Pattern.compile("tetracubed-core-(\\d+(?:\\.\\d+)*)\\+([\\w.]+)\\.jar");
    private static final AtomicBoolean busy = new AtomicBoolean();

    static void register(ApiLink link) {
        Path running = runningJar();
        if (running == null) return; // not running from a jar, as in development
        removeOlder(running);

        link.onCommand("update", (server, command) -> {
            if (!busy.compareAndSet(false, true)) return;
            Thread thread = new Thread(() -> {
                try {
                    download(link, running, command);
                } catch (InterruptedException e) {
                    Thread.currentThread().interrupt();
                } catch (IOException | RuntimeException e) {
                    link.problem("couldn't download the mod update, so it keeps its current version: " + e.getMessage());
                } finally {
                    busy.set(false);
                }
            }, "tetracubed-update");
            thread.setDaemon(true);
            thread.start();
        });
    }

    private static void download(ApiLink link, Path running, JsonObject command) throws IOException, InterruptedException {
        String url = command.get("url").getAsString();
        String file = command.get("file").getAsString();
        String version = command.get("version").getAsString();
        Matcher ours = JAR.matcher(running.getFileName().toString());
        Matcher theirs = JAR.matcher(file);
        if (!url.startsWith(RELEASES)) throw new IOException("it isn't from this mod's releases");
        if (!ours.matches() || !theirs.matches() || !theirs.group(2).equals(ours.group(2))) {
            throw new IOException("it's for a different Minecraft version");
        }
        if (compare(theirs.group(1), ours.group(1)) <= 0) return; // not newer than what's running

        Path target = running.resolveSibling(file);
        if (!Files.exists(target)) {
            Path part = running.resolveSibling(file + ".part");
            try (HttpClient http = HttpClient.newBuilder().followRedirects(HttpClient.Redirect.NORMAL)
                    .connectTimeout(Duration.ofSeconds(20)).build()) {
                int status = http.send(HttpRequest.newBuilder(URI.create(url)).timeout(Duration.ofMinutes(5)).build(),
                        HttpResponse.BodyHandlers.ofFile(part)).statusCode();
                if (status != 200) throw new IOException("the download replied HTTP " + status);
                if (!Hashes.read(part).equalsIgnoreCase(command.get("sha256").getAsString())) {
                    throw new IOException("the download didn't match what was expected");
                }
                Files.move(part, target, StandardCopyOption.ATOMIC_MOVE);
            } finally {
                Files.deleteIfExists(part);
            }
            TetracubedCore.LOG.info("Tetracubed Core {} is downloaded, and will be used from the next restart", version);
        }
        link.event("updated", version);
    }

    /** Copies of this mod older than the one running, left behind by earlier updates. */
    private static void removeOlder(Path running) {
        Matcher ours = JAR.matcher(running.getFileName().toString());
        if (!ours.matches()) return;
        try (Stream<Path> files = Files.list(running.getParent())) {
            for (Path file : files.toList()) {
                String name = file.getFileName().toString();
                Matcher other = JAR.matcher(name);
                boolean older = other.matches() && compare(other.group(1), ours.group(1)) < 0;
                if (older || (name.startsWith("tetracubed-core-") && name.endsWith(".jar.part"))) Files.deleteIfExists(file);
            }
        } catch (IOException e) {
            // Still in use, or not ours to delete. Fabric keeps using the newest either way.
        }
    }

    private static Path runningJar() {
        return FabricLoader.getInstance().getModContainer("tetracubed-core")
                .flatMap(mod -> mod.getOrigin().getPaths().stream().findFirst())
                .filter(path -> path.getFileName().toString().endsWith(".jar"))
                .map(path -> path.toAbsolutePath().normalize()).orElse(null);
    }

    private static int compare(String one, String other) {
        int[] a = Arrays.stream(one.split("\\.")).mapToInt(Integer::parseInt).toArray();
        int[] b = Arrays.stream(other.split("\\.")).mapToInt(Integer::parseInt).toArray();
        return Arrays.compare(a, b);
    }

    private Updates() {}
}
