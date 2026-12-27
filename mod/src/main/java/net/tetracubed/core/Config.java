package net.tetracubed.core;

import com.google.gson.Gson;
import com.google.gson.GsonBuilder;
import com.google.gson.JsonParseException;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.Set;
import java.util.TreeMap;
import net.fabricmc.loader.api.FabricLoader;

/**
 * Read from config/tetracubed/config.json. The code comes from the API, and is the
 * API's address, its certificate's fingerprint and this world's token, separated by
 * slashes. On ECS it comes from the environment.
 */
public record Config(String code, Map<String, Boolean> modules) {
    /** Set by the API when it runs someone else's world. Turns "sharing" on. */
    static final boolean SHARED_ON_ECS = "true".equals(System.getenv("TETRACUBED_SHARED"));
    private static final Gson GSON = new GsonBuilder().setPrettyPrinting().create();

    /**
     * These let someone else change this server or its world, so its owner has to
     * ask for them. The API turns them on for the worlds it hosts itself.
     */
    private static final Set<String> OPT_IN = Set.of("sharing", "commands", "ops", "restore");
    private static final Set<String> TURNED_ON_BY_API = Set.of(
            Objects.requireNonNullElse(System.getenv("TETRACUBED_ENABLE"), "").split(","));
    private static final List<String> ALL = List.of(
            "status", "announcements", "sessions", "safe_stop", "backups", "sharing", "commands", "ops", "restore", "updates");

    public boolean isOn(String module) {
        if (!OPT_IN.contains(module)) return modules.getOrDefault(module, true);
        return TURNED_ON_BY_API.contains(module) || (module.equals("sharing") && SHARED_ON_ECS)
                || modules.getOrDefault(module, false);
    }

    /** Sent to the API, so it can say why something isn't available here. */
    public List<String> on() {
        return ALL.stream().filter(this::isOn).toList();
    }

    public boolean isConnected() {
        return code.split("/").length == 3;
    }

    String url() {
        return "https://" + code.split("/")[0];
    }

    String fingerprint() {
        return code.split("/")[1];
    }

    String token() {
        return code.split("/")[2];
    }

    private static final Path FILE = FabricLoader.getInstance().getConfigDir().resolve("tetracubed/config.json");

    /** The same settings with a different code. */
    Config withCode(String code) {
        return new Config(code.strip(), modules);
    }

    void save() {
        try {
            Files.createDirectories(FILE.getParent());
            Files.writeString(FILE, GSON.toJson(this));
        } catch (IOException e) {
            // It still works until the next restart, which is when it would be read.
            TetracubedCore.LOG.error("Couldn't save the code to {}: {}", FILE, e.getMessage());
        }
    }

    public static Config load() {
        Path path = FILE;
        Config file = new Config("", new TreeMap<>(Map.of(
                "status", true, "announcements", true, "sessions", true, "safe_stop", true, "backups", true, "sharing", false, "commands", false, "ops", false, "restore", false, "updates", true)));
        try {
            if (Files.exists(path)) {
                Config read = GSON.fromJson(Files.readString(path), Config.class);
                if (read != null) file = read;
            } else {
                Files.createDirectories(path.getParent());
                Files.writeString(path, GSON.toJson(file));
            }
        } catch (IOException | JsonParseException e) {
            // A bad config must never stop Minecraft from starting.
            TetracubedCore.LOG.error("Couldn't use {}: {}", path, e.getMessage());
        }
        return new Config(
                setting("TETRACUBED_CODE", file.code).strip(),
                file.modules == null ? Map.of() : file.modules);
    }

    private static String setting(String variable, String fallback) {
        String value = System.getenv(variable);
        if (value != null && !value.isBlank()) return value;
        return fallback == null ? "" : fallback;
    }
}
