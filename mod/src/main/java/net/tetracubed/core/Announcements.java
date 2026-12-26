package net.tetracubed.core;

import net.fabricmc.fabric.api.event.lifecycle.v1.ServerLifecycleEvents;
import net.fabricmc.fabric.api.message.v1.ServerMessageEvents;
import net.minecraft.network.chat.contents.TranslatableContents;

/**
 * Forwards joins, leaves, deaths and advancements to Discord.
 *
 * Minecraft already words all of these for in-game chat, so this just listens to
 * that. It follows gamerules such as showDeathMessages for free.
 */
final class Announcements {
    static void register(ApiLink link) {
        ServerLifecycleEvents.SERVER_STARTED.register(
                server -> link.event("ready", "✅ The server is ready to join!"));

        ServerMessageEvents.GAME_MESSAGE.register((server, message, overlay) -> {
            if (!(message.getContents() instanceof TranslatableContents text)) return;
            String key = text.getKey();
            String icon = key.startsWith("multiplayer.player.joined") ? "➡️"
                    : key.startsWith("multiplayer.player.left") ? "⬅️"
                    : key.startsWith("death.") ? "💀"
                    : key.startsWith("chat.type.advancement.") ? "🏆"
                    : null;
            if (icon != null) link.event("announcement", icon + " " + message.getString());
        });
    }

    private Announcements() {}
}
