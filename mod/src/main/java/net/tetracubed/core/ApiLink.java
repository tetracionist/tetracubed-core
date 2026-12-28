package net.tetracubed.core;

import com.google.gson.Gson;
import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import java.io.IOException;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.time.Duration;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.Executors;
import java.util.concurrent.LinkedBlockingDeque;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.function.BiConsumer;
import java.util.function.Consumer;
import net.minecraft.server.MinecraftServer;

/**
 * The only class that talks to the API. Every few seconds it sends the latest
 * status and any queued events, and receives commands in the reply.
 *
 * All networking happens on its own thread, so a slow or missing API can never
 * lag the game. Unsent events are kept and retried. Problems are sent to the API,
 * which does the logging; the server's console only hears whether the link has
 * ever worked.
 */
public class ApiLink {
    private static final int INTERVAL_SECONDS = 5;
    private static final int MAX_EVENTS = 200;
    private static final int MAX_MESSAGE = 1500;

    private record Event(String type, String message) {}

    private final Gson gson = new Gson();
    private volatile HttpClient http; // null until there's a code
    private final ScheduledExecutorService thread = newThread("tetracubed-api");
    private final ScheduledExecutorService clock = newThread("tetracubed-clock");
    private final List<Consumer<MinecraftServer>> everySecond = new ArrayList<>();
    private final LinkedBlockingDeque<Event> events = new LinkedBlockingDeque<>(MAX_EVENTS);
    private final Map<String, BiConsumer<MinecraftServer, JsonObject>> commands = new ConcurrentHashMap<>();
    private volatile Config config;
    private volatile long created;
    private volatile String lastProblem;
    private boolean linked; // a report has got through at least once
    private boolean warned;
    private long lastReport;  // when one last got through
    private boolean lost;     // said that the connection has gone
    private volatile Map<String, Object> status = Map.of();

    ApiLink(Config config) {
        use(config);
    }

    /** Start using this code. Also how a running server is linked, or given a new code. */
    void use(Config config) {
        this.config = config;
        this.http = !config.isConnected() ? null : HttpClient.newBuilder()
                .version(HttpClient.Version.HTTP_1_1) // all uvicorn speaks
                .sslContext(OnlyTrust.certificate(config.fingerprint()))
                .connectTimeout(Duration.ofSeconds(5)).build();
        created = System.nanoTime();
        linked = false;
        warned = false;
        lost = false;
        sendMods = true;
    }

    Config config() {
        return config;
    }

    /** Report in now. Returns null if that worked, or what went wrong. Never on the server thread. */
    String check(MinecraftServer server) {
        if (http == null) return "no code has been set. Use: tetracubed link <code>";
        send(server);
        return linked ? null : lastProblem;
    }

    /** Queue something for Discord, or for the API itself if the message is empty. */
    public void event(String type, String message) {
        Event event = new Event(type, message.substring(0, Math.min(message.length(), MAX_MESSAGE)));
        while (!events.offerLast(event)) events.pollFirst(); // full: drop the oldest
    }

    /** Something went wrong. The API logs it, once it can be reached. */
    public void problem(String message) {
        event("problem", message);
    }

    /** Run something on the network thread. */
    void later(Runnable task) {
        thread.execute(task);
    }

    /** Set the status fields sent with every report. */
    public void status(Map<String, Object> fields) {
        status = fields;
    }

    /** Handle a command from the API. The handler runs on the server thread. */
    public void onCommand(String type, BiConsumer<MinecraftServer, JsonObject> handler) {
        commands.put(type, handler);
    }

    /**
     * Run something on the server thread once a second. Use this rather than tick
     * events: Minecraft stops ticking when it has been empty for a minute.
     */
    public void everySecond(Consumer<MinecraftServer> task) {
        everySecond.add(task);
    }

    /** Send now instead of waiting for the next report. */
    public void flush(MinecraftServer server) {
        thread.execute(() -> send(server));
    }

    void start(MinecraftServer server) {
        thread.scheduleWithFixedDelay(() -> send(server), 0, INTERVAL_SECONDS, TimeUnit.SECONDS);
        AtomicBoolean waiting = new AtomicBoolean();
        clock.scheduleAtFixedRate(() -> {
            // If the game is lagging, skip a beat rather than pile up work.
            if (!waiting.compareAndSet(false, true)) return;
            server.execute(() -> {
                waiting.set(false);
                everySecond.forEach(task -> task.accept(server));
            });
        }, 1, 1, TimeUnit.SECONDS);
    }

    void close() {
        clock.shutdownNow();
        thread.execute(() -> send(null));
        thread.shutdown();
        try {
            thread.awaitTermination(10, TimeUnit.SECONDS);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        }
    }

    private static ScheduledExecutorService newThread(String name) {
        return Executors.newSingleThreadScheduledExecutor(task -> {
            Thread thread = new Thread(task, name);
            thread.setDaemon(true);
            return thread;
        });
    }

    private static final long QUIET_NANOS = 60_000_000_000L;
    private volatile boolean sendMods = true;

    private void send(MinecraftServer server) {
        if (http == null) return; // not linked yet. Events wait until it is.
        List<Event> batch = new ArrayList<>(events);
        JsonObject body = gson.toJsonTree(status).getAsJsonObject();
        body.add("events", gson.toJsonTree(batch));
        body.add("modules", gson.toJsonTree(config.on()));
        // Mods only change at a restart, so the API is told once it can be reached.
        boolean withMods = sendMods;
        if (withMods) body.add("mods", gson.toJsonTree(Mods.list()));
        try {
            JsonObject reply = post("/mod/report", body);
            if (withMods) sendMods = false;

            // By identity: an equal event queued during the request must survive.
            events.removeIf(event -> batch.stream().anyMatch(sent -> sent == event));
            if (!linked) TetracubedCore.LOG.info("Connected to the Tetracubed API");
            if (lost) TetracubedCore.LOG.info("Reconnected to the Tetracubed API");
            linked = true;
            lost = false;
            lastReport = System.nanoTime();
            Hub.heard(reply);
            if (server != null) run(server, reply);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        } catch (Exception e) {
            // The API is offline, so try again next time. Catch everything: an
            // exception here would silently end the schedule.
            lastProblem = e instanceof Refused && e.getMessage().contains("HTTP 401")
                    ? "the API refused the code. Ask for a new one"
                    : "the API couldn't be reached. Check the code was pasted whole";
            sayIfNeverLinked();
            sayIfLost();
        }
    }

    /** The API answered, but said no. */
    static final class Refused extends IOException {
        Refused(String message) {
            super(message);
        }
    }

    /**
     * Whoever set this up needs to know if it has never worked. Said once, after
     * giving it a minute, and then nothing more: an API that goes offline later is
     * not this server's problem.
     */
    private void sayIfNeverLinked() {
        if (linked || warned || System.nanoTime() - created < 60_000_000_000L) return;
        warned = true;
        TetracubedCore.LOG.warn("Not connected to the Tetracubed API: {}. Still trying, quietly.", lastProblem);
    }

    /**
     * Said once when the API has been out of reach for a minute, which is longer
     * than it takes to restart, and once more when it's back. Nothing in between.
     */
    private void sayIfLost() {
        if (!linked || lost || System.nanoTime() - lastReport < QUIET_NANOS) return;
        lost = true;
        TetracubedCore.LOG.warn("Disconnected from the Tetracubed API. This server carries on as normal, and "
                + "reconnects by itself. Until then it isn't backed up and Discord can't see it.");
    }

    /** Call the API and wait for the reply. Never use this on the server thread. */
    JsonObject post(String path, Object body) throws IOException, InterruptedException {
        try {
            return send(path, body);
        } catch (Refused e) {
            throw e;
        } catch (IOException e) {
            // Often a connection that had just been closed. A report goes again next
            // time anyway; anything else is worth one more try before giving up.
            if (path.equals("/mod/report")) throw e;
            Thread.sleep(Duration.ofSeconds(2));
            return send(path, body);
        }
    }

    /** As post, but give up at the first failure. For questions that can wait until next time. */
    JsonObject postOnce(String path, Object body) throws IOException, InterruptedException {
        return send(path, body);
    }

    private JsonObject send(String path, Object body) throws IOException, InterruptedException {
        HttpClient client = http;
        if (client == null) throw new IOException("no code has been set");
        HttpResponse<String> response = client.send(
                HttpRequest.newBuilder(URI.create(config.url() + path))
                        .timeout(path.equals("/mod/report") ? Duration.ofSeconds(8) : Duration.ofMinutes(2))
                        .header("Authorization", "Bearer " + config.token())
                        .header("Content-Type", "application/json")
                        .POST(HttpRequest.BodyPublishers.ofString(gson.toJson(body)))
                        .build(),
                HttpResponse.BodyHandlers.ofString());
        if (response.statusCode() != 200) {
            throw new Refused("the API replied HTTP " + response.statusCode() + " "
                    + response.body().substring(0, Math.min(200, response.body().length())));
        }
        return gson.fromJson(response.body(), JsonObject.class);
    }

    private void run(MinecraftServer server, JsonObject reply) {
        for (JsonElement element : reply.getAsJsonArray("commands")) {
            JsonObject command = element.getAsJsonObject();
            String type = command.get("type").getAsString();
            var handler = commands.get(type);
            if (handler == null) problem("doesn't know the command " + type + ". It may need a newer mod");
            else server.execute(() -> handler.accept(server, command));
        }
    }
}
