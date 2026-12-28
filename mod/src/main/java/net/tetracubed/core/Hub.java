package net.tetracubed.core;

import com.google.gson.Gson;
import com.google.gson.GsonBuilder;
import com.google.gson.JsonArray;
import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import com.google.gson.JsonParser;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;
import java.util.regex.Pattern;
import net.fabricmc.fabric.api.networking.v1.ServerPlayConnectionEvents;
import net.minecraft.server.MinecraftServer;

/**
 * Moving players between worlds. On the hub (a small world the API marks with
 * TETRACUBED_HUB) everyone who joins is shown a menu of worlds. Choosing one hands
 * them over, after asking the API to start it if it's off. On every other world,
 * "tetracubed hub" sends a player back.
 *
 * Minecraft's own commands do the work: "dialog" shows the menu and "transfer"
 * hands a player to another server, so this needs nothing on players' computers.
 */
final class Hub {
    static final boolean IS_HUB = "true".equals(System.getenv("TETRACUBED_HUB"));
    private static final Gson GSON = new GsonBuilder().disableHtmlEscaping().create();
    private static final Pattern HOST = Pattern.compile("[A-Za-z0-9.\\-]{1,253}");
    private static final Pattern NAME = Pattern.compile("[A-Za-z0-9_]{1,16}");

    private static volatile JsonArray worlds = new JsonArray(); // as the API last described them
    private static volatile String hubAddress;                  // on other worlds: where the hub is, if it's on
    private static final Map<String, String> waiting = new ConcurrentHashMap<>(); // player -> the world they chose
    private static final Set<String> toGreet = ConcurrentHashMap.newKeySet();
    private static int seconds;

    static void register(ApiLink link) {
        if (!IS_HUB) return;
        ServerPlayConnectionEvents.JOIN.register((handler, sender, server) ->
                toGreet.add(handler.getPlayer().getName().getString()));
        ServerPlayConnectionEvents.DISCONNECT.register((handler, server) ->
                waiting.remove(handler.getPlayer().getName().getString()));
        link.everySecond(server -> {
            if (server.getPlayerList().getPlayers().isEmpty()) return;
            // Ask often enough that a world coming online is noticed, and no more.
            if (seconds++ % 5 == 0 || !toGreet.isEmpty()) link.later(() -> refresh(server, link));
        });
    }

    /** The API's reply to a report says where the hub is, on worlds that aren't it. */
    static void heard(JsonObject reply) {
        hubAddress = reply.has("hub") && !reply.get("hub").isJsonNull() ? reply.get("hub").getAsString() : null;
    }

    private static void refresh(MinecraftServer server, ApiLink link) {
        try {
            worlds = link.post("/mod/hub/worlds", Map.of()).getAsJsonArray("worlds");
        } catch (Exception e) {
            return; // the API is out of reach. The last list stands, and nothing is said.
        }
        server.execute(() -> {
            for (String player : List.copyOf(toGreet)) {
                toGreet.remove(player);
                showMenu(server, player);
            }
            for (Map.Entry<String, String> entry : waiting.entrySet()) {
                JsonObject world = find(entry.getValue());
                if (world != null && ready(world) && waiting.remove(entry.getKey(), entry.getValue())) {
                    tell(server, entry.getKey(), entry.getValue() + " is ready. Sending you there.");
                    transfer(server, entry.getKey(), world.get("address").getAsString());
                }
            }
        });
    }

    /** The on-screen menu: one button per world. */
    static void showMenu(MinecraftServer server, String player) {
        if (!NAME.matcher(player).matches()) return;
        List<String> buttons = new ArrayList<>();
        for (JsonElement element : worlds) {
            JsonObject world = element.getAsJsonObject();
            String name = world.get("name").getAsString();
            buttons.add("{label:" + GSON.toJson(name + " · " + world.get("about").getAsString())
                    + ",action:{type:\"minecraft:run_command\",command:" + GSON.toJson("tetracubed go " + name) + "}}");
        }
        if (buttons.isEmpty()) {
            tell(server, player, "There are no worlds to visit yet.");
            return;
        }
        run(server, "dialog show " + player + " {type:\"minecraft:multi_action\",title:\"Tetracubed\","
                + "body:[{type:\"minecraft:plain_message\",contents:\"Choose a world. One that's off takes a few minutes to start.\"}],"
                + "actions:[" + String.join(",", buttons) + "],columns:1,after_action:\"close\",exit_action:{label:\"Stay here\"}}");
        tell(server, player, "Type /tetracubed worlds to see the menu again.");
    }

    /** A player chose a world: hand them over, or start it and hand them over when it's ready. */
    static void go(MinecraftServer server, ApiLink link, String player, String name) {
        JsonObject world = find(name);
        if (world == null) {
            tell(server, player, "There's no world called " + name + ".");
            return;
        }
        if (ready(world)) {
            transfer(server, player, world.get("address").getAsString());
            return;
        }
        boolean trusted = listed(server, "ops.json", player) || listed(server, "whitelist.json", player);
        waiting.put(player, name);
        link.later(() -> {
            String said;
            try {
                said = link.post("/mod/hub/start", Map.of("world", name, "player", player, "trusted", trusted))
                        .get("message").getAsString();
            } catch (Exception e) {
                waiting.remove(player, name);
                said = "Couldn't ask for " + name + " to be started. Try again in a minute.";
            }
            String message = said;
            server.execute(() -> tell(server, player, message));
        });
    }

    /** From any other world: back to the hub. */
    static void back(MinecraftServer server, String player) {
        if (IS_HUB) tell(server, player, "You're in the hub.");
        else if (hubAddress == null) tell(server, player, "The hub isn't on at the moment.");
        else transfer(server, player, hubAddress);
    }

    private static JsonObject find(String name) {
        for (JsonElement element : worlds) {
            if (element.getAsJsonObject().get("name").getAsString().equals(name)) return element.getAsJsonObject();
        }
        return null;
    }

    private static boolean ready(JsonObject world) {
        return world.get("ready").getAsBoolean() && !world.get("address").isJsonNull();
    }

    /** Whoever runs the hub decides who may spend money: its operators, and the players on its whitelist. */
    private static boolean listed(MinecraftServer server, String file, String player) {
        try {
            Path path = server.getServerDirectory().resolve(file);
            if (!Files.exists(path)) return false;
            for (JsonElement entry : JsonParser.parseString(Files.readString(path)).getAsJsonArray()) {
                if (entry.getAsJsonObject().get("name").getAsString().equalsIgnoreCase(player)) return true;
            }
        } catch (Exception e) {
            // An unreadable list trusts nobody.
        }
        return false;
    }

    private static void transfer(MinecraftServer server, String player, String address) {
        int colon = address.lastIndexOf(':');
        String host = colon < 0 ? address : address.substring(0, colon);
        String port = colon < 0 ? "25565" : address.substring(colon + 1);
        if (!HOST.matcher(host).matches() || !port.matches("[0-9]{1,5}") || !NAME.matcher(player).matches()) return;
        run(server, "transfer " + host + " " + port + " " + player);
    }

    static void tell(MinecraftServer server, String player, String text) {
        if (!NAME.matcher(player).matches()) return;
        run(server, "tellraw " + player + " " + GSON.toJson(Map.of("text", text, "color", "green")));
    }

    private static void run(MinecraftServer server, String command) {
        server.getCommands().performPrefixedCommand(server.createCommandSourceStack().withSuppressedOutput(), command);
    }

    private Hub() {}
}
