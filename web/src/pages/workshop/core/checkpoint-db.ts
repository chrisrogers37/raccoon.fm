// The database is opened only by the isolated recovery adapter. Keep network
// requests and order encoding outside the lock and the IDB transaction.
export const databaseName = "raccoon.fm.workshop.checkpoints";

function openDatabase(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open(databaseName, 1);
    let blocked = false;
    request.onblocked = () => {
      blocked = true;
      reject(new Error("Checkpoint database upgrade blocked"));
    };
    request.onupgradeneeded = () => {
      const db = request.result;
      db.createObjectStore("consent");
      db.createObjectStore("orders").createIndex("editedAt", "editedAt");
    };
    request.onerror = () => reject(request.error);
    request.onsuccess = () => {
      const db = request.result;
      db.onversionchange = () => db.close();
      if (blocked) db.close();
      else resolve(db);
    };
  });
}

export function readRequest<T>(request: IDBRequest<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    request.onerror = () => reject(request.error);
    request.onsuccess = () => resolve(request.result);
  });
}

/** Only await IDB requests in the callback. Success means the transaction committed. */
export function checkpointTransaction<T>(
  run: (consent: IDBObjectStore, orders: IDBObjectStore) => Promise<T>,
): Promise<T> {
  return navigator.locks.request(databaseName, async () => {
    const db = await openDatabase();
    try {
      const tx = db.transaction(["consent", "orders"], "readwrite", { durability: "strict" });
      const committed = new Promise<void>((resolve, reject) => {
        tx.oncomplete = () => resolve();
        tx.onabort = () => reject(tx.error ?? new Error("Checkpoint transaction aborted"));
      });
      try {
        const result = await run(tx.objectStore("consent"), tx.objectStore("orders"));
        await committed;
        return result;
      } catch (error) {
        try { tx.abort(); } catch { /* The browser already finished the transaction. */ }
        await committed.catch(() => {});
        throw error;
      }
    } finally {
      db.close();
    }
  });
}
