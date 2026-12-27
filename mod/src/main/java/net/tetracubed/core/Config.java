package net.tetracubed.core;

import com.google.gson.Gson;
import com.google.gson.GsonBuilder;
import com.google.gson.JsonParseException;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Map;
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

    public boolean isOn(String module) {
        // Sharing decides whether the world may open, so it has to be asked for.
        if (module.equals("sharing")) return SHARED_ON_ECS || modules.getOrDefault(module, false);
        return modules.getOrDefault(module, true);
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

    public static Config load() {
        Path path = FabricLoader.getInstance().getConfigDir().resolve("tetracubed/config.json");
        Config file = new Config("", new TreeMap<>(Map.of(
                "status", true, "announcements", true, "sessions", true, "safe_stop", true, "backups", true, "sharing", false, "commands", true)));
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
