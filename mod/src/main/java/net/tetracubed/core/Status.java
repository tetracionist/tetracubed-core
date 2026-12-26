package net.tetracubed.core;

import java.util.List;
import java.util.Map;
import net.minecraft.server.MinecraftServer;

/** Who's online, how long it's been empty, and how well the server is running. */
final class Status {
    private static long lastActive;

    static void register(ApiLink link) {
        lastActive = System.nanoTime();
        link.everySecond(server -> link.status(read(server)));
    }

    private static Map<String, Object> read(MinecraftServer server) {
        List<String> players = server.getPlayerList().getPlayers().stream()
                .map(player -> player.getName().getString()).toList();
        if (!players.isEmpty()) lastActive = System.nanoTime();

        Runtime memory = Runtime.getRuntime();
        return Map.of(
                "players", players,
                "max_players", server.getMaxPlayers(),
                "idle_seconds", (System.nanoTime() - lastActive) / 1_000_000_000L,
                "tick_ms", Math.round(server.getAverageTickTimeNanos() / 10_000.0) / 100.0,
                "memory_used_mb", (memory.totalMemory() - memory.freeMemory()) >> 20,
                "memory_max_mb", memory.maxMemory() >> 20);
    }

    private Status() {}
}
