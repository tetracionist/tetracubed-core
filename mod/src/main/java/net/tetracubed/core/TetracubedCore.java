package net.tetracubed.core;

import java.util.Map;
import java.util.function.Consumer;
import net.fabricmc.api.DedicatedServerModInitializer;
import net.fabricmc.fabric.api.event.lifecycle.v1.ServerLifecycleEvents;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

/** Loads the config, opens the API link and switches on the enabled modules. */
public class TetracubedCore implements DedicatedServerModInitializer {
    public static final Logger LOG = LoggerFactory.getLogger("tetracubed-core");

    /** To add a feature: write a class with a static register(ApiLink) and list it here. */
    private static final Map<String, Consumer<ApiLink>> MODULES = Map.of(
            "status", Status::register,
            "announcements", Announcements::register,
            "sessions", Sessions::register,
            "safe_stop", SafeStop::register,
            "backups", Backups::register,
            "sharing", Sharing::register,
            "commands", Remote::register);

    @Override
    public void onInitializeServer() {
        Config config = Config.load();
        if (!config.isConnected()) {
            LOG.warn("No code set, or it's incomplete, so the mod is doing nothing. See config/tetracubed/config.json");
            return;
        }

        ApiLink link = new ApiLink(config);
        // Before the modules: sharing decides which copy to open, and a restore changes the copy.
        if (config.isOn("restore")) Restore.atStartup(link);
        MODULES.forEach((name, register) -> {
            if (config.isOn(name)) register.accept(link);
        });

        ServerLifecycleEvents.SERVER_STARTED.register(link::start);
        // Sent with the final report, so the API can tell a shutdown from a crash.
        ServerLifecycleEvents.SERVER_STOPPING.register(server -> link.event("stopped", ""));
        // STOPPED rather than STOPPING, so every module has queued its last events.
        ServerLifecycleEvents.SERVER_STOPPED.register(server -> link.close());
    }
}
