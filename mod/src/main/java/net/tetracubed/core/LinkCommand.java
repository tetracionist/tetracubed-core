package net.tetracubed.core;

import com.mojang.brigadier.CommandDispatcher;
import com.mojang.brigadier.arguments.StringArgumentType;
import net.minecraft.commands.CommandSourceStack;
import net.minecraft.commands.Commands;
import net.minecraft.network.chat.Component;
import net.minecraft.server.MinecraftServer;
import net.minecraft.server.permissions.PermissionCheck;
import net.minecraft.server.permissions.Permissions;

/**
 * "tetracubed link <code>" connects this server to the API without a restart, and
 * "tetracubed status" says whether it's connected. For the console and operators.
 */
final class LinkCommand {
    static void register(CommandDispatcher<CommandSourceStack> dispatcher, ApiLink link) {
        dispatcher.register(Commands.literal("tetracubed")
                .requires(Commands.hasPermission(new PermissionCheck.Require(Permissions.COMMANDS_ADMIN)))
                .then(Commands.literal("link").then(Commands.argument("code", StringArgumentType.greedyString())
                        .executes(context -> {
                            Config config = link.config().withCode(StringArgumentType.getString(context, "code"));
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
                .then(Commands.literal("status").executes(context -> {
                    report(context.getSource(), link, "");
                    return 1;
                })));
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
