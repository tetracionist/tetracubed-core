package net.tetracubed.core;

import java.util.List;
import net.fabricmc.fabric.api.networking.v1.ServerPlayConnectionEvents;
import net.minecraft.ChatFormatting;
import net.minecraft.network.chat.Component;
import net.minecraft.server.MinecraftServer;

/**
 * On "prepare_stop": count down in chat, disconnect everyone, save, then tell the
 * API it can go ahead. The API does the actual stopping.
 */
final class SafeStop {
    private static final Component CLOSING = Component.literal("The server is shutting down. See you next time!");
    /** If the stop never comes, let players back in rather than locking them out. */
    private static final int LOCK_SECONDS = 5 * 60;

    private static int countdown = -1; // seconds left, or -1 when not counting
    private static int locked;         // seconds left refusing players

    static void register(ApiLink link) {
        link.onCommand("prepare_stop", (server, command) -> {
            if (countdown >= 0 || locked > 0) return;
            boolean empty = server.getPlayerList().getPlayerCount() == 0;
            countdown = empty ? 0 : command.get("seconds").getAsInt();
        });
        link.everySecond(server -> count(server, link));
        ServerPlayConnectionEvents.JOIN.register((handler, sender, server) -> {
            if (locked > 0) handler.disconnect(CLOSING);
        });
    }

    private static void count(MinecraftServer server, ApiLink link) {
        if (locked > 0) locked--;
        if (countdown < 0) return;

        if (countdown == 0) {
            locked = LOCK_SECONDS;
            List.copyOf(server.getPlayerList().getPlayers())
                    .forEach(player -> player.connection.disconnect(CLOSING));
            boolean saved = server.saveEverything(false, true, true);
            TetracubedCore.LOG.info("Saved before shutdown: {}", saved);
            link.event("ready_to_stop", "");
            link.flush(server);
        } else if (countdown % 10 == 0 || countdown <= 5) {
            server.getPlayerList().broadcastSystemMessage(
                    Component.literal("Server stopping in " + countdown + "s").withStyle(ChatFormatting.GOLD), false);
        }
        countdown--;
    }

    private SafeStop() {}
}
