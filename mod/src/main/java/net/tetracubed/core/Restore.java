package net.tetracubed.core;

import com.google.gson.JsonObject;
import java.io.IOException;
import java.util.Map;

/**
 * If someone has asked for a backup to be restored, swap it in before Minecraft
 * opens the world. The world it replaces is kept beside it, never deleted.
 */
final class Restore {
    static void atStartup(ApiLink link) {
        try {
            // One quick try: with the API offline, the server just starts as normal.
            if (!link.postOnce("/mod/restore/begin", Map.of()).get("restore").getAsBoolean()) return;
            TetracubedCore.LOG.info("Restoring a backup. The world it replaces will be kept beside it");
            Sharing.install(link, true, null);
            JsonObject done = link.post("/mod/restore/done", Map.of());
            // A shared world: this copy is now the newest, as if it had been played here.
            if (done.has("version")) Sharing.mark(done.get("version").getAsInt(), true);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        } catch (IOException | RuntimeException e) {
            link.problem("couldn't check for, or finish, a restore: " + e);
        }
    }

    private Restore() {}
}
