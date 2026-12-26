package net.tetracubed.core;

import java.time.Duration;
import java.util.Comparator;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.stream.Collectors;
import net.fabricmc.fabric.api.entity.event.v1.ServerLivingEntityEvents;
import net.fabricmc.fabric.api.event.lifecycle.v1.ServerLifecycleEvents;
import net.minecraft.server.MinecraftServer;
import net.minecraft.server.level.ServerPlayer;

/**
 * Posts a recap when a session ends. A session runs from the first join until the
 * server stops or has been empty for a while, so it suits always-on servers too.
 */
final class Sessions {
    private static final int EMPTY_SECONDS_TO_END = 5 * 60;

    private static class Stats {
        int seconds;
        int deaths;
    }

    private static final Map<String, Stats> players = new LinkedHashMap<>();
    private static int emptySeconds;

    static void register(ApiLink link) {
        link.everySecond(server -> count(server, link));
        ServerLivingEntityEvents.AFTER_DEATH.register((entity, source) -> {
            if (entity instanceof ServerPlayer player) stats(player).deaths++;
        });
        ServerLifecycleEvents.SERVER_STOPPING.register(server -> end(link));
    }

    private static void count(MinecraftServer server, ApiLink link) {
        var online = server.getPlayerList().getPlayers();
        online.forEach(player -> stats(player).seconds++);
        emptySeconds = online.isEmpty() ? emptySeconds + 1 : 0;
        if (emptySeconds >= EMPTY_SECONDS_TO_END) end(link);
    }

    private static Stats stats(ServerPlayer player) {
        return players.computeIfAbsent(player.getName().getString(), name -> new Stats());
    }

    private static void end(ApiLink link) {
        if (players.isEmpty()) return;
        String lines = players.entrySet().stream()
                .sorted(Comparator.comparingInt(entry -> -entry.getValue().seconds))
                .map(entry -> "• %s: played %s, died %d time%s".formatted(
                        entry.getKey(), time(entry.getValue().seconds),
                        entry.getValue().deaths, entry.getValue().deaths == 1 ? "" : "s"))
                .collect(Collectors.joining("\n"));
        link.event("session", "🌙 Session over. Tonight's recap:\n" + lines);
        players.clear();
    }

    private static String time(int seconds) {
        Duration duration = Duration.ofSeconds(seconds);
        return duration.toHours() > 0
                ? "%dh %dm".formatted(duration.toHours(), duration.toMinutesPart())
                : duration.toMinutes() + "m";
    }

    private Sessions() {}
}
