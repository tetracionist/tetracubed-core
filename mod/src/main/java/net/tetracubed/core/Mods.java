package net.tetracubed.core;

import java.io.InputStream;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.DigestInputStream;
import java.security.MessageDigest;
import java.util.ArrayList;
import java.util.Collection;
import java.util.HexFormat;
import java.util.List;
import java.util.Map;
import java.util.TreeMap;
import net.fabricmc.loader.api.FabricLoader;
import net.fabricmc.loader.api.ModContainer;
import net.fabricmc.loader.api.metadata.ModOrigin;

/**
 * The mods in this server's mods folder. The API is told what they are, so their
 * owner can see them, and asks for a copy of any that can't be downloaded anywhere.
 */
final class Mods {
    private static final Path FOLDER = FabricLoader.getInstance().getGameDir().resolve("mods").toAbsolutePath().normalize();

    /** Each mod loaded from a jar in the mods folder, not those packed inside another. */
    static List<Map<String, String>> list() {
        List<Map<String, String>> mods = new ArrayList<>();
        for (ModContainer mod : FabricLoader.getInstance().getAllMods()) {
            try {
                if (mod.getOrigin().getKind() != ModOrigin.Kind.PATH) continue;
                Path jar = mod.getOrigin().getPaths().get(0).toAbsolutePath().normalize();
                if (!FOLDER.equals(jar.getParent()) || !Files.isRegularFile(jar)) continue;
                mods.add(Map.of(
                        "id", mod.getMetadata().getId(),
                        "name", mod.getMetadata().getName(),
                        "version", mod.getMetadata().getVersion().getFriendlyString(),
                        "file", jar.getFileName().toString(),
                        "sha1", sha1(jar)));
            } catch (Exception e) {
                // One odd mod shouldn't hide the rest.
            }
        }
        return mods;
    }

    /** The named jars, by the name each is stored under in a backup. Only ever from the mods folder. */
    static Map<String, Path> jars(Collection<String> names) {
        Map<String, Path> jars = new TreeMap<>();
        for (String name : names) {
            Path jar = FOLDER.resolve(name).normalize();
            if (FOLDER.equals(jar.getParent()) && name.endsWith(".jar") && Files.isRegularFile(jar)) {
                jars.put("mods/" + name, jar);
            }
        }
        return jars;
    }

    private static String sha1(Path file) throws Exception {
        MessageDigest digest = MessageDigest.getInstance("SHA-1");
        try (InputStream in = new DigestInputStream(Files.newInputStream(file), digest)) {
            in.transferTo(java.io.OutputStream.nullOutputStream());
        }
        return HexFormat.of().formatHex(digest.digest());
    }

    private Mods() {}
}
