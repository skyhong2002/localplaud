package org.localplaud.android;

import android.system.ErrnoException;
import android.system.Os;
import android.system.OsConstants;
import java.io.DataInputStream;
import java.io.DataOutputStream;
import java.io.EOFException;
import java.io.FileDescriptor;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.io.UTFDataFormatException;
import java.nio.charset.StandardCharsets;
import java.nio.file.DirectoryIteratorException;
import java.nio.file.DirectoryStream;
import java.nio.file.Files;
import java.nio.file.LinkOption;
import java.nio.file.NoSuchFileException;
import java.nio.file.Path;
import java.nio.file.attribute.BasicFileAttributes;
import java.nio.file.StandardCopyOption;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.HashSet;
import java.util.List;
import java.util.Locale;
import java.util.Set;
import java.util.UUID;

final class RecordingUploadQueue {
    private static final long MAX_AUDIO_BYTES = 2L * 1024 * 1024 * 1024;
    private static final Object LOCK = new Object();
    private static final Set<String> EXTENSIONS = new HashSet<>(Arrays.asList(
            "mp3", "mp4", "m4a", "wav", "ogg", "opus", "webm", "flac", "aac", "amr"));
    private final Path directory;
    private final DirectorySync directorySync;
    private final OpenMetadata metadataReader;

    interface OpenMetadata {
        InputStream open(Path path) throws IOException;
    }
    private Diagnostics lastDiagnostics = new Diagnostics();
    final String captureScope;

    RecordingUploadQueue(Path privateDirectory, String captureScope) {
        this(privateDirectory, captureScope, RecordingUploadQueue::syncAndroidDirectory);
    }

    RecordingUploadQueue(Path privateDirectory, String captureScope, DirectorySync directorySync) {
        this(privateDirectory, captureScope, directorySync, Files::newInputStream);
    }

    RecordingUploadQueue(Path privateDirectory, String captureScope, DirectorySync directorySync,
            OpenMetadata metadataReader) {
        this.metadataReader = metadataReader;
        requireIdentifier(captureScope);
        this.captureScope = captureScope;
        this.directorySync = directorySync;
        directory = privateDirectory.toAbsolutePath().normalize().resolve(digest(captureScope));
    }

    static RecordingUploadQueue forOrigin(Path privateDirectory, String origin, String captureScope) {
        return new RecordingUploadQueue(privateDirectory.resolve(digest(origin)), captureScope);
    }

    static RecordingUploadQueue forOrigin(Path privateDirectory, String origin, String captureScope,
            DirectorySync directorySync) {
        return new RecordingUploadQueue(privateDirectory.resolve(digest(origin)), captureScope, directorySync);
    }

    interface OpenAudio {
        InputStream open() throws IOException;
    }

    interface DirectorySync {
        void sync(Path path) throws IOException;
    }

    static final class Diagnostics {
        int quarantined;
        int failed;
        int unavailable;
        final List<Retained> retained = new ArrayList<>();

        void quarantine(Path folder) throws IOException {
            BasicFileAttributes audio = isFolder(folder) ? attributes(folder.resolve("audio")) : null;
            retained.add(new Retained(folder, null, audio != null && audio.isRegularFile() && audio.size() > 0));
            quarantined++;
        }

        String summary() {
            return quarantined + " quarantined, " + failed + " failed, " + unavailable + " unavailable";
        }
    }

    static final class Retained {
        private final Path folder;
        final Entry failed;
        final boolean hasAudio;

        private Retained(Path folder, Entry failed, boolean hasAudio) {
            this.folder = folder;
            this.failed = failed;
            this.hasAudio = hasAudio;
        }

        String label() {
            if (failed != null) {
                return failed.filename + " · " + failed.uploadId.toString().substring(0, 8);
            }
            String id = folder.getFileName().toString().substring("quarantine-".length());
            return id.substring(0, Math.min(12, id.length()));
        }

        boolean canRetry() {
            return failed != null && failed.failureStatus != 409;
        }
    }

    private void validate(Retained item) throws IOException {
        if (!directory.equals(item.folder.getParent()) || !isFolder(item.folder)) {
            throw new IOException("Wrong queue or missing recording");
        }
        if (item.failed != null) {
            recoverMarkers(item.folder);
            Entry current = read(item.folder);
            if (!item.failed.uploadId.equals(current.uploadId)
                    || !item.failed.failureStatus.equals(current.failureStatus)) {
                throw new IOException("Recording status changed");
            }
        }
    }

    void requeue(Retained item) throws IOException {
        synchronized (LOCK) {
            validate(item);
            if (!item.canRetry()) {
                throw new IOException("Cannot retry this recording");
            }
            Files.deleteIfExists(item.folder.resolve("failed.partial"));
            Files.delete(item.folder.resolve("failed"));
            syncDirectory(item.folder);
        }
    }

    void exportAudio(Retained item, OutputStream output) throws IOException {
        synchronized (LOCK) {
            validate(item);
            Path audio = item.folder.resolve("audio");
            if (!item.hasAudio || !regularFile(audio)) {
                throw new IOException("Audio unavailable");
            }
            try (InputStream input = Files.newInputStream(audio, LinkOption.NOFOLLOW_LINKS)) {
                byte[] buffer = new byte[64 * 1024];
                int count;
                while ((count = input.read(buffer)) != -1) {
                    output.write(buffer, 0, count);
                }
            }
        }
    }

    static final class Entry {
        final UUID uploadId;
        final String filename;
        final Path audio;
        final String receiptId;
        final Integer failureStatus;
        private final String storageKey;

        private Entry(UUID uploadId, String filename, Path audio, String receiptId,
                Integer failureStatus, String storageKey) {
            this.uploadId = uploadId;
            this.filename = filename;
            this.audio = audio;
            this.receiptId = receiptId;
            this.failureStatus = failureStatus;
            this.storageKey = storageKey;
        }
    }

    Entry enqueue(String recordingKey, String filename, long expectedBytes, OpenAudio audio)
            throws IOException {
        requireIdentifier(recordingKey);
        if (!validFilename(filename) || expectedBytes <= 0 || expectedBytes > MAX_AUDIO_BYTES) {
            throw new IllegalArgumentException("Invalid recording metadata");
        }
        synchronized (LOCK) {
            createDirectoriesDurably(directory);
            String storageKey = digest(recordingKey);
            Path target = directory.resolve(storageKey);
            if (attributes(directory.resolve("quarantine-" + storageKey)) != null) {
                throw new IOException("Recording is quarantined");
            }
            if (attributes(target) == null) {
                try (DirectoryStream<Path> paths = Files.newDirectoryStream(directory, "partial-*")) {
                    for (Path path : paths) {
                        Entry staged;
                        try {
                            recoverMarkers(path);
                            staged = read(path);
                        } catch (MalformedEntry error) {
                            continue;
                        }
                        if (storageKey.equals(staged.storageKey)) {
                            publishStaging(path, staged);
                            break;
                        }
                    }
                } catch (DirectoryIteratorException error) {
                    throw error.getCause();
                }
            }
            if (attributes(target) != null) {
                recoverMarkers(target);
                syncDirectory(target);
                syncDirectory(directory);
                return read(target);
            }
            Path staging = Files.createTempDirectory(directory, "partial-");
            UUID uploadId = UUID.randomUUID();
            try (InputStream input = audio.open();
                    FileOutputStream output = new FileOutputStream(staging.resolve("audio").toFile())) {
                long total = 0;
                byte[] buffer = new byte[64 * 1024];
                int bytes;
                while ((bytes = input.read(buffer)) != -1) {
                    total += bytes;
                    if (total > expectedBytes) {
                        throw new IOException("Recorder sent more audio than expected");
                    }
                    output.write(buffer, 0, bytes);
                }
                if (total != expectedBytes) {
                    throw new IOException("Recording transfer incomplete");
                }
                output.getFD().sync();
            }
            writeMetadata(staging.resolve("entry"), uploadId.toString(), filename,
                    Long.toString(expectedBytes), storageKey);
            syncDirectory(staging);
            Files.move(staging, target, StandardCopyOption.ATOMIC_MOVE);
            syncDirectory(directory);
            return read(target);
        }
    }

    List<Entry> pending() throws IOException {
        synchronized (LOCK) {
            List<Entry> entries = new ArrayList<>();
            Diagnostics diagnostics = new Diagnostics();
            if (attributes(directory) == null) {
                lastDiagnostics = diagnostics;
                return entries;
            }
            if (!isFolder(directory)) {
                throw new IOException("Queue directory unavailable");
            }
            syncDirectory(directory);
            List<Path> folders = new ArrayList<>();
            try (DirectoryStream<Path> paths = Files.newDirectoryStream(directory)) {
                for (Path path : paths) {
                    folders.add(path);
                }
            } catch (DirectoryIteratorException error) {
                throw error.getCause();
            }
            folders.sort(Path::compareTo);
            for (Path path : folders) {
                String name = path.getFileName().toString();
                try {
                    if (name.startsWith("quarantine-")) {
                        diagnostics.quarantine(path);
                        continue;
                    }
                    if (!name.startsWith("partial-") && !name.matches("[a-f0-9]{64}")) {
                        continue;
                    }
                    recoverMarkers(path);
                    Entry entry = read(path);
                    if (name.startsWith("partial-")) {
                        path = publishStaging(path, entry);
                        entry = read(path);
                    }
                    syncDirectory(path);
                    if (entry.receiptId != null) {
                        deleteAcknowledgedAudio(path.resolve("audio"));
                        syncDirectory(path);
                    } else if (entry.failureStatus != null) {
                        diagnostics.failed++;
                        diagnostics.retained.add(new Retained(path, entry, true));
                    } else {
                        entries.add(entry);
                    }
                } catch (MalformedEntry error) {
                    try {
                        diagnostics.quarantine(quarantine(path));
                    } catch (IOException quarantineError) {
                        diagnostics.unavailable++;
                    }
                } catch (IOException error) {
                    diagnostics.unavailable++;
                }
            }
            lastDiagnostics = diagnostics;
            return entries;
        }
    }

    Diagnostics lastScan() {
        synchronized (LOCK) {
            return lastDiagnostics;
        }
    }

    Diagnostics diagnostics() throws IOException {
        synchronized (LOCK) {
            pending();
            return lastDiagnostics;
        }
    }

    static boolean isPermanentFailure(int status) {
        return status == 413 || status == 415 || status == 422 || status == 409;
    }

    private Entry readForResponse(Path folder) throws IOException {
        // Another in-flight request may have reported a conflict since requirePending().
        recoverMarkers(folder);
        Entry current = read(folder);
        if (Integer.valueOf(409).equals(current.failureStatus)) {
            throw new IOException("Recording has an upload conflict");
        }
        return current;
    }

    void markFailed(Entry entry, int status) throws IOException {
        if (!isPermanentFailure(status)) {
            throw new IllegalArgumentException("Not a permanent upload failure");
        }
        synchronized (LOCK) {
            requireOwnedAudio(entry);
            Path folder = entry.audio.getParent();
            Entry current = readForResponse(folder);
            if (!entry.uploadId.equals(current.uploadId) || current.receiptId != null) {
                throw new IOException("Failure does not match queued recording");
            }
            writeMetadata(folder.resolve("failed.partial"), Integer.toString(status), entry.uploadId.toString());
            Files.move(folder.resolve("failed.partial"), folder.resolve("failed"),
                    StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING);
            syncDirectory(folder);
        }
    }

    void acknowledge(Entry entry, String receiptId) throws IOException {
        if (receiptId == null || !receiptId.matches("local-sync-[0-9a-f]{32}")) {
            throw new IllegalArgumentException("Invalid upload receipt");
        }
        synchronized (LOCK) {
            requireOwnedAudio(entry);
            Path folder = entry.audio.getParent();
            Entry current = readForResponse(folder);
            if (!entry.uploadId.equals(current.uploadId)
                    || (current.receiptId != null && !receiptId.equals(current.receiptId))) {
                throw new IOException("Upload receipt does not match the queued recording");
            }
            if (current.receiptId == null) {
                Path marker = folder.resolve("receipt.partial");
                writeMetadata(marker, receiptId, entry.uploadId.toString());
                Files.move(marker, folder.resolve("receipt"), StandardCopyOption.ATOMIC_MOVE);
            }
            syncDirectory(directory);
            syncDirectory(folder);
            deleteAcknowledgedAudio(entry.audio);
            syncDirectory(folder);
        }
    }

    void requireOwnedAudio(Entry entry) {
        if (entry.audio == null || entry.failureStatus != null
                || !directory.equals(entry.audio.getParent().getParent())) {
            throw new IllegalArgumentException("Entry belongs to a different queue or is already sent");
        }
    }

    void requirePending(Entry entry) throws IOException {
        synchronized (LOCK) {
            requireOwnedAudio(entry);
            recoverMarkers(entry.audio.getParent());
            Entry current = read(entry.audio.getParent());
            if (!entry.uploadId.equals(current.uploadId) || current.receiptId != null
                    || current.failureStatus != null) {
                throw new IOException("Recording is no longer pending upload");
            }
        }
    }

    // Files.exists/isRegularFile also return false for I/O errors. Never mistake an
    // unreadable receipt or rejection for an absent marker and resend its audio.
    private static BasicFileAttributes attributes(Path path) throws IOException {
        try {
            return Files.readAttributes(path, BasicFileAttributes.class, LinkOption.NOFOLLOW_LINKS);
        } catch (NoSuchFileException absent) {
            return null;
        }
    }

    private static boolean regularFile(Path path) throws IOException {
        BasicFileAttributes attrs = attributes(path);
        return attrs != null && attrs.isRegularFile();
    }

    private static boolean isFolder(Path path) throws IOException {
        BasicFileAttributes attrs = attributes(path);
        return attrs != null && attrs.isDirectory();
    }

    private static final class MalformedEntry extends IOException {
        MalformedEntry(String message) {
            super(message);
        }
    }

    private void recoverMarkers(Path folder) throws IOException {
        if (!isFolder(folder)
                || !regularFile(folder.resolve("entry"))) {
            return;
        }
        String uploadId;
        try (DataInputStream metadata = new DataInputStream(metadataReader.open(folder.resolve("entry")))) {
            uploadId = metadata.readUTF();
        } catch (EOFException | UTFDataFormatException error) {
            throw new MalformedEntry("Invalid queued upload ID");
        }
        for (String name : new String[]{"receipt", "failed"}) {
            Path partial = folder.resolve(name + ".partial");
            Path target = folder.resolve(name);
            if (attributes(partial) == null) {
                continue;
            }
            if (attributes(target) != null) {
                // Either failure could be a conflict. Keep both for review.
                if ("failed".equals(name)) {
                    throw new MalformedEntry("Multiple upload failure markers");
                }
                continue;
            }
            if (!regularFile(partial)) {
                throw new MalformedEntry("Invalid staged marker");
            }
            boolean valid;
            try (DataInputStream marker = new DataInputStream(metadataReader.open(partial))) {
                String value = marker.readUTF();
                valid = "receipt".equals(name) ? value.matches("local-sync-[0-9a-f]{32}")
                        : isPermanentFailure(Integer.parseInt(value));
                valid = valid && uploadId.equals(marker.readUTF()) && marker.read() == -1;
            } catch (EOFException | UTFDataFormatException | IllegalArgumentException error) {
                valid = false;
            }
            // A torn rejection may have been a conflict. Never retry it as pending.
            if (!valid && "failed".equals(name)) {
                throw new MalformedEntry("Incomplete staged upload failure");
            }
            if (valid) {
                syncFile(partial);
                publish(partial, target);
                syncDirectory(folder);
            }
        }
    }

    private Entry read(Path folder) throws IOException {
        if (!isFolder(folder)
                || !regularFile(folder.resolve("entry"))) {
            throw new MalformedEntry("Invalid queued recording directory");
        }
        try (DataInputStream metadata = new DataInputStream(metadataReader.open(folder.resolve("entry")))) {
            UUID uploadId = UUID.fromString(metadata.readUTF());
            String filename = metadata.readUTF();
            if (!validFilename(filename)) {
                throw new MalformedEntry("Invalid queued recording filename");
            }
            long expectedBytes = -1;
            String storageKey = digest(uploadId.toString());
            if (metadata.available() > 0) {
                expectedBytes = Long.parseLong(metadata.readUTF());
                storageKey = metadata.readUTF();
                if (expectedBytes <= 0 || expectedBytes > MAX_AUDIO_BYTES
                        || !storageKey.matches("[a-f0-9]{64}") || metadata.read() != -1) {
                    throw new MalformedEntry("Invalid queued recording metadata");
                }
            }
            Path receipt = folder.resolve("receipt");
            if (attributes(receipt) != null) {
                if (!regularFile(receipt)) {
                    throw new MalformedEntry("Invalid saved upload receipt");
                }
                try (DataInputStream sent = new DataInputStream(metadataReader.open(receipt))) {
                    String receiptId = sent.readUTF();
                    if (!receiptId.matches("local-sync-[0-9a-f]{32}")
                            || !uploadId.toString().equals(sent.readUTF())
                            || sent.read() != -1) {
                        throw new MalformedEntry("Invalid saved upload receipt");
                    }
                    return new Entry(uploadId, filename, null, receiptId, null, storageKey);
                }
            }
            Path audio = folder.resolve("audio");
            if (!regularFile(audio) || Files.size(audio) <= 0
                    || Files.size(audio) > MAX_AUDIO_BYTES
                    || (expectedBytes != -1 && Files.size(audio) != expectedBytes)) {
                throw new MalformedEntry("Queued audio is missing or incomplete");
            }
            Integer failureStatus = null;
            Path failure = folder.resolve("failed");
            if (attributes(failure) != null) {
                if (!regularFile(failure)) {
                    throw new MalformedEntry("Invalid saved upload failure");
                }
                try (DataInputStream failed = new DataInputStream(metadataReader.open(failure))) {
                    failureStatus = Integer.parseInt(failed.readUTF());
                    if (!isPermanentFailure(failureStatus)
                            || !uploadId.toString().equals(failed.readUTF()) || failed.read() != -1) {
                        throw new MalformedEntry("Invalid saved upload failure");
                    }
                }
            }
            return new Entry(uploadId, filename, audio, null, failureStatus, storageKey);
        } catch (EOFException | UTFDataFormatException | IllegalArgumentException error) {
            throw new MalformedEntry("Invalid queued recording metadata");
        }
    }

    private static void writeMetadata(Path path, String... values) throws IOException {
        try (FileOutputStream output = new FileOutputStream(path.toFile());
                DataOutputStream data = new DataOutputStream(output)) {
            for (String value : values) {
                data.writeUTF(value);
            }
            output.getFD().sync();
        }
    }

    private Path quarantine(Path path) throws IOException {
        // Reserve the original recording key so rediscovery cannot mint a new upload ID.
        Path target = directory.resolve("quarantine-" + path.getFileName());
        Files.move(path, target, StandardCopyOption.ATOMIC_MOVE);
        syncDirectory(directory);
        return target;
    }

    private Path publishStaging(Path staging, Entry entry) throws IOException {
        Path target = directory.resolve(entry.storageKey);
        if (attributes(target) != null) {
            throw new IOException("Conflicting staged recording");
        }
        if (entry.audio != null) {
            syncFile(entry.audio);
        }
        syncFile(staging.resolve("entry"));
        syncDirectory(staging);
        publish(staging, target);
        syncDirectory(directory);
        return target;
    }

    private static boolean validFilename(String filename) {
        return filename != null && !filename.trim().isEmpty() && filename.length() <= 255
                && filename.indexOf('/') < 0 && filename.indexOf('\\') < 0
                && filename.chars().noneMatch(Character::isISOControl)
                && EXTENSIONS.contains(filename.substring(filename.lastIndexOf('.') + 1).toLowerCase(Locale.ROOT))
                && filename.lastIndexOf('.') > 0;
    }

    private void createDirectoriesDurably(Path path) throws IOException {
        if (attributes(path) == null) {
            createDirectoriesDurably(path.getParent());
            Files.createDirectory(path);
        }
        syncDirectory(path);
        if (path.getParent() != null) {
            syncDirectory(path.getParent());
        }
    }

    private static void syncFile(Path path) throws IOException {
        try (FileOutputStream file = new FileOutputStream(path.toFile(), true)) {
            file.getFD().sync();
        } catch (IOException error) {
            throw new DurabilityException(error);
        }
    }

    private static void publish(Path source, Path target) throws IOException {
        try {
            Files.move(source, target, StandardCopyOption.ATOMIC_MOVE);
        } catch (IOException error) {
            throw new DurabilityException(error);
        }
    }

    private static void deleteAcknowledgedAudio(Path audio) throws IOException {
        try {
            Files.deleteIfExists(audio);
        } catch (IOException error) {
            throw new DurabilityException(error);
        }
    }

    private void syncDirectory(Path path) throws IOException {
        try {
            directorySync.sync(path);
        } catch (IOException error) {
            throw new DurabilityException(error);
        }
    }

    private static void syncAndroidDirectory(Path path) throws IOException {
        try {
            FileDescriptor descriptor = Os.open(path.toString(), OsConstants.O_RDONLY, 0);
            try {
                if (!OsConstants.S_ISDIR(Os.fstat(descriptor).st_mode)) {
                    throw new IOException("Queue path is not a directory");
                }
                Os.fsync(descriptor);
            } finally {
                Os.close(descriptor);
            }
        } catch (ErrnoException error) {
            throw new IOException("Queue directory could not be synchronized", error);
        }
    }

    private static final class DurabilityException extends IOException {
        DurabilityException(IOException cause) {
            super("Queue durability could not be confirmed", cause);
        }
    }

    private static void requireIdentifier(String value) {
        if (value == null || value.trim().isEmpty() || value.length() > 1024) {
            throw new IllegalArgumentException("Missing or invalid identifier");
        }
    }

    private static String digest(String value) {
        try {
            byte[] bytes = MessageDigest.getInstance("SHA-256").digest(value.getBytes(StandardCharsets.UTF_8));
            StringBuilder hex = new StringBuilder(bytes.length * 2);
            for (byte part : bytes) {
                hex.append(Character.forDigit((part >> 4) & 15, 16));
                hex.append(Character.forDigit(part & 15, 16));
            }
            return hex.toString();
        } catch (NoSuchAlgorithmException error) {
            throw new AssertionError(error);
        }
    }
}
