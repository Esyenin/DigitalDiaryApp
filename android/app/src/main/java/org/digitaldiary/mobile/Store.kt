package org.digitaldiary.mobile

import android.content.Context
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper
import android.net.Uri
import androidx.documentfile.provider.DocumentFile
import org.json.JSONArray
import org.json.JSONObject
import java.time.Instant
import java.util.UUID

fun JSONArray.objects() = List(length()) { getJSONObject(it) }

data class Card(val data: JSONObject, val pending: Int, val conflict: String) {
    val id = data.getInt("lesson")
    val students = data.getJSONArray("students").objects()
    val done = data.getBoolean("complete")
}

class Store(private val context: Context) : SQLiteOpenHelper(context, "diary.db", null, 1) {
    private val prefs = context.getSharedPreferences("exchange", Context.MODE_PRIVATE)
    val device = prefs.getString("device", null) ?: UUID.randomUUID().toString().also {
        check(prefs.edit().putString("device", it).commit())
    }
    var folder: String
        get() = prefs.getString("tree", "")!!
        set(value) { prefs.edit().putString("tree", value).apply() }

    override fun onCreate(db: SQLiteDatabase) {
        db.execSQL("CREATE TABLE lessons(id INTEGER PRIMARY KEY, version INTEGER, body TEXT)")
        db.execSQL("CREATE TABLE queue(id TEXT PRIMARY KEY, lesson INTEGER, body TEXT, error TEXT DEFAULT '')")
    }
    override fun onUpgrade(db: SQLiteDatabase, oldVersion: Int, newVersion: Int) = Unit

    private fun queue(id: Int) = readableDatabase.rawQuery(
        "SELECT body,error FROM queue WHERE lesson=? ORDER BY rowid", arrayOf(id.toString())
    ).use { cursor ->
        buildList {
            while (cursor.moveToNext()) add(JSONObject(cursor.getString(0)) to cursor.getString(1))
        }
    }

    fun cards(): List<Card> = readableDatabase.rawQuery("SELECT body FROM lessons", null).use { cursor ->
        buildList {
            while (cursor.moveToNext()) {
                val data = JSONObject(cursor.getString(0))
                val pending = queue(data.getInt("lesson"))
                var error = pending.firstOrNull { it.second.isNotEmpty() }?.second ?: ""
                for ((op, _) in pending) {
                    if (op.getString("grant") != data.getString("grant")) {
                        error = "Назначение устройства изменено"
                        break
                    }
                    if (op.getString("kind") == "finish") {
                        data.put("complete", true).put("completed", op.getString("at"))
                    } else {
                        data.getJSONArray("students").objects().find {
                            it.getInt("id") == op.getInt("student")
                        }?.put("status", op.getString("status"))
                    }
                }
                add(Card(data, pending.size, error))
            }
        }
    }.sortedBy { it.data.getString("date") + it.data.getJSONObject("schedule").getString("time") }

    fun record(id: Int, student: Int, kind: String, status: String, at: Instant) {
        val db = writableDatabase
        db.beginTransaction()
        try {
            val card = cards().first { it.id == id }
            val lesson = card.data
            check(lesson.getString("device") == device && card.conflict.isEmpty())
            if (kind == "finish" && card.done) return
            if (kind == "present" || kind == "late") {
                val current = card.students.first { it.getInt("id") == student }
                if (current.getString("status") == kind) return
                check(current.getString("status") == "absent")
            }
            check(kind == "correct" || (kind == "late") == card.done)
            val previous = queue(id).lastOrNull()?.first?.getString("id") ?: ""
            val oid = UUID.randomUUID().toString()
            val op = JSONObject().put("v", 1).put("id", oid).put("lesson", id)
                .put("device", device).put("grant", lesson.getString("grant"))
                .put("kind", kind).put("student", student).put("status", status)
                .put("at", at.toString()).put("base", lesson.getString("base")).put("previous", previous)
            db.execSQL("INSERT INTO queue(id,lesson,body) VALUES(?,?,?)", arrayOf<Any>(oid, id, op.toString()))
            db.setTransactionSuccessful()
        } finally { db.endTransaction() }
    }

    private fun load(file: DocumentFile) = context.contentResolver.openInputStream(file.uri)!!
        .bufferedReader().use { JSONObject(it.readText()) }

    private fun accept(data: JSONObject) {
        require(data.getInt("v") == 1)
        val card = Card(data, 0, "")
        val version = data.getLong("version")
        val db = writableDatabase
        db.beginTransaction()
        try {
            val old = db.rawQuery("SELECT version FROM lessons WHERE id=?", arrayOf(card.id.toString()))
                .use { if (it.moveToFirst()) it.getLong(0) else 0L }
            if (version > old) {
                val acks = data.getJSONArray("acks")
                val confirmed = (0 until acks.length()).map { acks.getString(it) }.toSet()
                for ((op, _) in queue(card.id)) {
                    val oid = op.getString("id")
                    if (oid in confirmed) db.delete("queue", "id=?", arrayOf(oid))
                }
                db.execSQL("INSERT OR REPLACE INTO lessons VALUES(?,?,?)", arrayOf<Any>(card.id, version, data.toString()))
            }
            db.setTransactionSuccessful()
        } finally { db.endTransaction() }
    }

    fun sync() {
        check(folder.isNotBlank()) { "Выберите папку обмена" }
        val root = DocumentFile.fromTreeUri(context, Uri.parse(folder))!!
        val dirs = root.listFiles().associateBy { it.name }
        val input = dirs["to_phone"] ?: error("Нет каталога to_phone")
        val output = dirs["from_phone"] ?: error("Нет каталога from_phone")
        val files = output.listFiles().associateBy { it.name }
        fun send(name: String, body: String) {
            val existing = files[name]
            if (existing != null && runCatching { load(existing).toString() == body }.getOrDefault(false)) return
            val file = existing ?: output.createFile("application/json", name) ?: error("Нет доступа к записи")
            context.contentResolver.openOutputStream(file.uri, "wt")!!.use { it.write(body.toByteArray()) }
        }
        send("dda-device-$device.json", JSONObject().put("device", device).toString())
        val outgoing = readableDatabase.rawQuery("SELECT id,body FROM queue ORDER BY rowid", null).use {
            buildList { while (it.moveToNext()) add(it.getString(0) to it.getString(1)) }
        }
        for ((id, body) in outgoing) send("dda-op-$id.json", body)
        var invalid = 0
        for (file in input.listFiles()) {
            val name = file.name ?: continue
            try {
                if (name.matches(Regex("dda-lesson-[0-9]+[.]json"))) {
                    val data = load(file)
                    require(name == "dda-lesson-${data.getInt("lesson")}.json")
                    accept(data)
                } else if (name.startsWith("dda-conflict-")) {
                    val data = load(file)
                    writableDatabase.execSQL("UPDATE queue SET error=? WHERE id=?",
                        arrayOf(data.getString("error"), data.getString("id")))
                }
            } catch (e: Exception) {
                android.util.Log.w("Diary", "Ошибка чтения $name", e)
                invalid++
            }
        }
        check(invalid == 0) { "Не прочитано файлов: $invalid" }
    }
}
