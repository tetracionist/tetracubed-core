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

/** Read from config/tetracubed/config.json. On ECS the address and token come from the environment. */
public record Config(String api_url, String token, Map<String, Boolean> modules) {
    private static final Gson GSON = new GsonBuilder().setPrettyPrinting().create();

    public boolean isConnected() {
        return !api_url.isBlank() && !token.isBlank();
    }

    public static Config load() {
        Path path = FabricLoader.getInstance().getConfigDir().resolve("tetracubed/config.json");
        Config file = new Config("", "", new TreeMap<>(Map.of(
                "status", true, "announcements", true, "sessions", true, "safe_stop", true, "backups", true)));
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
                setting("TETRACUBED_API_URL", file.api_url).replaceAll("/+$", ""),
                setting("TETRACUBED_TOKEN", file.token),
                file.modules == null ? Map.of() : file.modules);
    }

    private static String setting(String variable, String fallback) {
        String value = System.getenv(variable);
        if (value != null && !value.isBlank()) return value;
        return fallback == null ? "" : fallback;
    }
}
