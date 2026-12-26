---
title: "When You Can't Change a File and a Database Together: Overwriting Objects with One Commit"
description: "DevCloud's S3 kept object content in files and ETags in SQLite, and a crash could leave the two out of step. Random file names and a single database commit fixed it."
date: 2026-12-26T18:00:00+09:00
tags: [go, devcloud, s3, sqlite, storage]
---

It is common to keep large data in files and the information about it in a database. The S3 in DevCloud, a server that imitates AWS APIs on your machine, does this too. Object content goes on disk, and metadata such as the size and ETag goes into SQLite. I killed the server with `kill -9` 100 times while it was overwriting and deleting objects. 13 objects ended up with content that did not match their ETag.

Replacing a file and committing to a database are separate operations. Nothing changes both at once, so if the process dies in between, only one has changed. Changing the order did not solve it, so I changed how files are named. The code is from [`7636e29`](https://github.com/skyoo2003/devcloud/tree/7636e297b28b33c8f66a02ce440fb99af438edc5), v1.7.0.

## Changing the order does not help

Whichever you change first, the file or the database, a crash in between leaves them out of step. The old version used the object's key as the file path. Uploading `photos/cat.jpg` created the file `photos/cat.jpg` under the bucket's directory. Now suppose you overwrite an existing key.

- If the file changes first and the process dies before the database changes, the new content has the old ETag.
- If the database changes first, the old content has the new ETag.

Either way there is a gap between two states. Replacing a file in place under the same name means that the object changes at two moments: when the file is replaced, and when the database commits.

Writing to a temporary file and then calling `rename` prevents one file from being half written. A reader sees either the whole old file or the whole new one. But `rename` and the database commit are still two operations. A broken file and two stores out of step are different problems, and `rename` solves only the first.

### The other options

| Method | Advantage | Drawback |
|---|---|---|
| Put the content in the database too | One transaction does it all | The database grows, and streaming large files is hard |
| Record the intended work first, and finish it at startup | You can keep the existing file names | You need recovery code, which has bugs of its own |
| Name each file by the hash of its content | The same content is stored once | Several objects share a file, so you have to count references before deleting |
| Use random names | One file per object, and nothing to recover | You have to delete orphans, files that no row points to |

If your objects are small and few, the first is the simplest. DevCloud already kept content in files. If you keep that structure, the last method leaves the simplest problem behind.

## Other problems with using keys as file names

There were problems even without a crash. An S3 key is a string, not a path.

- `p` and `p/q` are different objects, but in a file system `p` cannot be both a file and a directory.
- The default file system on macOS ignores case, so `Key` and `key` overwrote each other.
- A key with `//` in it turns into a different key when the path is cleaned.

Encoding the key into a file name avoids these problems, but the crash problem stays.

## Every write creates a new file with a random name

In the [new design](https://github.com/skyoo2003/devcloud/blob/7636e297b28b33c8f66a02ce440fb99af438edc5/internal/services/s3/store.go#L180-L197), every write creates a file with a new random name and stores that name in the metadata row. This is where `WriteObject` in `internal/services/s3/store.go` picks the name. `rand` is `crypto/rand`, which has had the `Text` function since Go 1.24.

```go
name := rand.Text()
f, err := os.OpenFile(filepath.Join(dir, name), os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o644)
```

An overwrite now goes in this order.

1. Write the file under a new name. No object points to it yet.
2. Commit the metadata row. It holds the new ETag and the new file name together.
3. Delete the old file.

The object changes at one moment only, the commit in step 2. Wherever the process dies, the outcome is known.

| Dies | Object | Left behind |
|---|---|---|
| During or right after step 1 | Old content, old ETag | The new file, as an orphan |
| Right after step 2 | New content, new ETag | The old file, as an orphan |
| After step 3 | New content, new ETag | Nothing |

A crash now leaves an orphan file instead of a mismatched object. You cannot repair a mismatched object, but you can find an orphan and delete it. At startup, the server deletes files that no row points to.

I ran the same 100 kills again. No object had a wrong ETag, and no file was left over. The keys that used to collide each returned their own content. File names have nothing to do with keys any more, so it does not matter what a key contains.

Renaming an object became an update of one row. I deleted all the code that moved several files and undid the moves when one failed.

## Don't let the cleanup delete a file that is being written

The code that deletes orphans is short, but it is the easiest place in this design to lose data. A file between steps 1 and 2 has just been written and is about to get its row. It looks exactly like a file left by a crash.

DevCloud cleans up only at startup, before it accepts requests, so no file can be in the middle of a write. It also [locks the data directory](/en/posts/2026/12/26/devcloud-sqlite-in-go/) so that no other process can use it. A service with several servers, or one that has to stay up, cannot do this. It should delete only files that are old enough. Pick a time well above your longest upload, such as a day, and delete only files older than that with no row pointing to them.

Readers have a similar gap. If you get the file name from the row, and another request overwrites the object just before you open the file, the file is already gone. DevCloud prevents this by putting requests under a lock. If you cannot share a lock, read the row again when the file is missing. You can also leave old files to the cleanup instead of deleting them right away.

## Existing data stayed where it was

I left existing S3 objects in their old location. The new version could have moved them all when it started. But a crash in the middle of a bulk move risks losing data.

If a row has no file name, the server reads the object from the old location, and it stores the object the new way the next time it is overwritten. The startup cleanup looks only inside the new directory and never touches the old one.

I could not do this everywhere. I later gave [Azure Blob and GCS](https://github.com/skyoo2003/devcloud/pull/237) random names too, and those two convert their data at startup. The old Blob records were stored with encoded names. Reading both forms would have meant a search every time an object was not found. Instead, if the process dies during the conversion, the next start continues it. I killed it eight times during a conversion and checked that every old object could still be read.

## Drawbacks and limits

You can no longer open the disk and find an object by its key. If you go back to an older version, it cannot read objects written by the new one. Part files of multipart uploads are still written in the old order.

The test covers a process dying. DevCloud does not call `fsync` when it creates a file, so it does not guarantee anything about a power failure. If you need that guarantee, sync the file and its directory before you commit the row.

With power failures in mind, step 3 needs another look too. DevCloud runs SQLite with `synchronous=NORMAL`. With this setting, a power failure can roll back recent commits. The row then points to the old file again, and step 3 has already deleted that file. You must not delete the old file until you know that the commit is on disk. Here too, the easiest solution is to delete later.

## Using this with a database and object storage

The same structure works for common features such as profile pictures. This Python example shows the idea. `s3` is a boto3 client, and `db` is an imaginary wrapper around a PostgreSQL connection.

```python
key = f"avatars/{uuid4()}"                  # no user ID or file name in the key
s3.put_object(Bucket=bucket, Key=key, Body=data)

with db.transaction():                      # this commit is the only moment of change
    old = db.scalar("SELECT avatar_key FROM users WHERE id = %s FOR UPDATE", user_id)
    db.execute("UPDATE users SET avatar_key = %s WHERE id = %s", key, user_id)
    if old:
        db.execute("INSERT INTO replaced_objects (key, replaced_at) VALUES (%s, now())", old)
```

It does not delete the old object right away. It records the key in `replaced_objects` with the time it was replaced. If a cleanup job deletes entries that are about a day old, a request that has just read the old key can still finish. An object whose transaction failed was never linked, so it is not in `replaced_objects`. Find those as described above, by looking for old objects that no row points to.

With a fixed key such as `avatars/{user_id}`, the first problem comes back. If the upload succeeds and the transaction fails, the picture has changed and the database has not. With a CDN in front, the old picture also stays at the same address. If the key is different every time, you never have to clear the cache.

Do not delete the object you just uploaded because the transaction returned an error. When the database is across a network, the commit may have succeeded and only the reply was lost. If you delete the object then, the row points to nothing. When you don't know whether it succeeded, leave the object and let the cleanup job decide. An object left behind costs a little storage. An object deleted by mistake cannot be brought back.

## Wrapping up

If you cannot change two stores together, make the object change with a commit in just one of them.

1. Write new data first, under a new name that nobody looks at. Do not modify what is already there.
2. Make the store that can commit atomically point to that name. The object changes only at this commit.
3. Delete data that nothing points to later.

If your service uses a database with an S3 bucket, use a random value for the object key instead of the user's file name, and store that key in the database row.

The change is in [#235](https://github.com/skyoo2003/devcloud/pull/235).
