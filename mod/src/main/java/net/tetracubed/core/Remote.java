package net.tetracubed.core;

import java.util.ArrayList;
import java.util.List;
import java.util.Set;
import net.minecraft.commands.CommandSource;
import net.minecraft.network.chat.Component;

/**
 * On "run": run a server command for the API and send back what the server said.
 * Only the commands listed here, so the API can manage the whitelist but can't,
 * say, make someone an operator.
 */
final class Remote {
    private static final Set<String> ALLOWED = Set.of("whitelist");

    static void register(ApiLink link) {
        link.onCommand("run", (server, command) -> {
            String line = command.get("command").getAsString();
            List<String> said = new ArrayList<>();
            if (ALLOWED.contains(line.split(" ")[0])) {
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
            } else {
                said.add("This mod doesn't run that command");
            }
            // The first line says which request this answers.
            link.event("result", command.get("id").getAsString() + "\n" + (said.isEmpty() ? "Done" : String.join("\n", said)));
            link.flush(server);
        });
    }

    private Remote() {}
}
