package net.tetracubed.core;

import com.google.gson.JsonElement;
import com.google.gson.JsonParser;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.List;
import net.minecraft.commands.CommandSource;
import net.minecraft.network.chat.Component;
import net.minecraft.server.MinecraftServer;

/**
 * On "run": run a server command for the API and send back what the server said.
 * Only the few commands listed here, each under a module this server's owner has
 * to switch on: "commands" for the whitelist, and "ops" for who is an operator.
 */
final class Remote {
    private static boolean registered;

    static void register(ApiLink link) {
        if (registered) return; // listed under both of its modules
        registered = true;
        link.onCommand("run", (server, command) -> {
            String line = command.get("command").getAsString();
            String first = line.split(" ")[0];
            List<String> said = new ArrayList<>();
            if (first.equals("whitelist") && link.config().isOn("commands")) {
                run(server, line, said);
            } else if ((first.equals("op") || first.equals("deop")) && link.config().isOn("ops")) {
                run(server, line, said);
            } else if (line.equals("ops") && link.config().isOn("ops")) {
                said.add(operators(server)); // Minecraft has no command that lists them
            } else {
                said.add("This mod doesn't run that command");
            }
            // The first line says which request this answers.
            link.event("result", command.get("id").getAsString() + "\n" + (said.isEmpty() ? "Done" : String.join("\n", said)));
            link.flush(server);
        });
    }

    private static void run(MinecraftServer server, String line, List<String> said) {
        CommandSource listener = new CommandSource() {
            @Override
            public void sendSystemMessage(Component message) {
                said.add(message.getString());
            }

            @Override
            public boolean acceptsSuccess() {
                return true;
            }

            @Override
            public boolean acceptsFailure() {
                return true;
            }

            @Override
            public boolean shouldInformAdmins() {
                return true; // operators see it in game, as if it were typed in the console
            }
        };
        server.getCommands().performPrefixedCommand(server.createCommandSourceStack().withSource(listener), line);
    }

    /** From ops.json, which the server rewrites whenever the list changes. */
    private static String operators(MinecraftServer server) {
        List<String> names = new ArrayList<>();
        try {
            Path file = server.getServerDirectory().resolve("ops.json");
            if (Files.exists(file)) {
                for (JsonElement entry : JsonParser.parseString(Files.readString(file)).getAsJsonArray()) {
                    names.add(entry.getAsJsonObject().get("name").getAsString());
                }
            }
        } catch (Exception e) {
            return "Couldn't read the list of operators";
        }
        return names.isEmpty() ? "There are no operators" : "Operators: " + String.join(", ", names);
    }

    private Remote() {}
}
