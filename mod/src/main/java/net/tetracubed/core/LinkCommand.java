package net.tetracubed.core;

import com.mojang.brigadier.CommandDispatcher;
import com.mojang.brigadier.arguments.ArgumentType;
import com.mojang.brigadier.arguments.StringArgumentType;
import net.minecraft.commands.CommandSourceStack;
import net.minecraft.commands.Commands;
import net.minecraft.network.chat.Component;
import net.minecraft.server.MinecraftServer;
import net.minecraft.server.permissions.PermissionCheck;
import net.minecraft.server.permissions.Permissions;

/**
 * "tetracubed link <code>" connects this server to the API without a restart, and
 * "tetracubed status" says whether it's connected. Those are for the console and
 * operators. "worlds", "go <world>" and "hub" move a player between worlds (see Hub).
 */
final class LinkCommand {
    static void register(CommandDispatcher<CommandSourceStack> dispatcher, ApiLink link) {
        dispatcher.register(Commands.literal("tetracubed")
                // For any player: moving between worlds
                .then(Commands.literal("worlds").executes(context -> {
                    String player = playerName(context.getSource());
                    if (player == null || !Hub.IS_HUB) return refuse(context.getSource(), "That only works for a player in the hub.");
                    Hub.showMenu(context.getSource().getServer(), player);
                    return 1;
                }))
                .then(Commands.literal("go").then(Commands.argument("world", restOfLine()).executes(context -> {
                    String player = playerName(context.getSource());
                    if (player == null || !Hub.IS_HUB) return refuse(context.getSource(), "That only works for a player in the hub.");
                    Hub.go(context.getSource().getServer(), link, player, context.getArgument("world", String.class).strip());
                    return 1;
                })))
                .then(Commands.literal("hub").executes(context -> {
                    String player = playerName(context.getSource());
                    if (player == null) return refuse(context.getSource(), "That only works for a player.");
                    Hub.back(context.getSource().getServer(), player);
                    return 1;
                }))
                // For the console and operators: linking this server to the API
                .then(Commands.literal("link").requires(admin()).then(Commands.argument("code", restOfLine())
                        .executes(context -> {
                            Config config = link.config().withCode(context.getArgument("code", String.class));
                            if (!config.isConnected()) {
                                context.getSource().sendFailure(Component.literal(
                                        "That isn't a whole code. It's one line with two slashes in it."));
                                return 0;
                            }
                            config.save();
                            link.use(config);
                            report(context.getSource(), link, "Code saved. ");
                            return 1;
                        })))
                .then(Commands.literal("status").requires(admin()).executes(context -> {
                    report(context.getSource(), link, "");
                    return 1;
                })));
    }

    private static java.util.function.Predicate<CommandSourceStack> admin() {
        return Commands.hasPermission(new PermissionCheck.Require(Permissions.COMMANDS_ADMIN));
    }

    private static String playerName(CommandSourceStack source) {
        return source.getPlayer() == null ? null : source.getPlayer().getName().getString();
    }

    private static int refuse(CommandSourceStack source, String why) {
        source.sendFailure(Component.literal(why));
        return 0;
    }

    /**
     * Everything typed after "link". From Minecraft 26.4 a command's arguments must be
     * Minecraft's own kind, which older versions don't have, so look for it by name.
     */
    @SuppressWarnings("unchecked")
    private static ArgumentType<String> restOfLine() {
        try {
            return (ArgumentType<String>) Class.forName("net.minecraft.commands.arguments.StringArgument")
                    .getMethod("greedyString").invoke(null);
        } catch (ReflectiveOperationException e) {
            return StringArgumentType.greedyString();
        }
    }

    /** Try the link now and tell whoever asked. Only they see the answer. */
    private static void report(CommandSourceStack source, ApiLink link, String prefix) {
        MinecraftServer server = source.getServer();
        link.later(() -> {
            String problem = link.check(server);
            server.execute(() -> {
                if (problem == null) source.sendSuccess(() -> Component.literal(prefix + "Connected to the Tetracubed API."), false);
                else source.sendFailure(Component.literal(prefix + "Not connected: " + problem + "."));
            });
        });
    }

    private LinkCommand() {}
}
