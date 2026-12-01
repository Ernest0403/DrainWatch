// cloud/mongo/init.js (run with: mongosh cloud/mongo/init.js). Safe to run more than once.
db = db.getSiblingDB("drainwatch");
db.readings.createIndex({ dev: 1, boot: 1, seq: 1 }, { unique: true });   // drops replayed duplicates
db.readings.createIndex({ dev: 1, ts: -1 });                              // history queries
db.readings.createIndex({ ts: 1 }, { expireAfterSeconds: 30 * 24 * 3600 }); // delete after 30 days
db.events.createIndex({ dev: 1, ts: -1 });
