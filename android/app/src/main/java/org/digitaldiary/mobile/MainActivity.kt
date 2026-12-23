package org.digitaldiary.mobile

import android.content.Intent
import android.net.Uri
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.BackHandler
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.compose.setContent
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.unit.dp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.lifecycleScope
import androidx.lifecycle.repeatOnLifecycle
import kotlinx.coroutines.*
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import java.time.Instant
import java.time.LocalDate
import java.time.LocalTime
import java.time.format.DateTimeFormatter

class MainActivity : ComponentActivity() {
    private val store by lazy { Store(applicationContext) }
    private val local = Mutex()
    private val checks = Channel<Unit>(Channel.CONFLATED)
    private var cards by mutableStateOf(emptyList<Card>())
    private var message by mutableStateOf("Открываем журнал…")
    private var working by mutableStateOf(false)

    private suspend fun updateCards(action: (() -> Unit)? = null) = local.withLock {
        cards = withContext(Dispatchers.IO) { action?.invoke(); store.cards() }
    }

    private suspend fun refresh() {
        working = true
        try {
            updateCards()
            if (store.folder.isEmpty()) {
                message = "Выберите папку обмена"
                return
            }
            withContext(Dispatchers.IO) { store.sync() }
            updateCards()
            message = "Проверено " + LocalTime.now().format(DateTimeFormatter.ofPattern("HH:mm:ss"))
        } catch (e: CancellationException) {
            throw e
        } catch (e: Exception) {
            android.util.Log.w("Diary", "Ошибка обмена", e)
            message = e.message ?: "Проверьте доступ к папке"
        } finally { working = false }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        lifecycleScope.launch {
            repeatOnLifecycle(Lifecycle.State.STARTED) {
                launch {
                    while (isActive) {
                        checks.trySend(Unit)
                        delay(10_000)
                    }
                }
                for (request in checks) refresh()
            }
        }
        setContent {
            val scheme = if (isSystemInDarkTheme()) darkColorScheme(
                background = Color(0xff171b22), surface = Color(0xff15171c), primary = Color(0xff9ec5ff)
            ) else lightColorScheme(background = Color(0xffeaf2ff), surface = Color.White,
                onSurface = Color(0xff07152d), primary = Color(0xff215bc5))
            MaterialTheme(colorScheme = scheme) { Journal() }
        }
    }

    @Composable
    private fun Journal() {
        var selected by rememberSaveable { mutableStateOf(0) }
        val card = cards.firstOrNull { it.id == selected }
        val picker = rememberLauncherForActivityResult(ActivityResultContracts.OpenDocumentTree()) { uri ->
            if (uri != null) {
                try {
                    contentResolver.takePersistableUriPermission(uri, Intent.FLAG_GRANT_READ_URI_PERMISSION or
                        Intent.FLAG_GRANT_WRITE_URI_PERMISSION)
                    store.folder = uri.toString()
                    checks.trySend(Unit)
                } catch (_: SecurityException) { message = "Нет доступа к выбранной папке" }
            }
        }
        BackHandler(card != null) { selected = 0 }
        Surface(color = MaterialTheme.colorScheme.background, modifier = Modifier.fillMaxSize()) {
            Column(Modifier.safeDrawingPadding().padding(horizontal = 16.dp, vertical = 8.dp)) {
                Row(verticalAlignment = Alignment.CenterVertically) {
                    if (card != null) TextButton(onClick = { selected = 0 }) { Text("‹ Назад") }
                    Text(if (card == null) "Расписание" else "Занятие", Modifier.weight(1f),
                        style = MaterialTheme.typography.titleLarge)
                    TextButton(onClick = { checks.trySend(Unit) }, enabled = !working) {
                        Text(if (working) "Обмен…" else "Синхронизация")
                    }
                }
                val count = card?.pending ?: cards.sumOf { it.pending }
                Text("$message · " + (if (card == null) "Всего в очереди" else "В очереди занятия") + ": $count",
                    style = MaterialTheme.typography.bodySmall)
                Spacer(Modifier.height(12.dp))
                if (card == null) {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        OutlinedButton(onClick = {
                            picker.launch(if (store.folder.isEmpty()) null else Uri.parse(store.folder))
                        }) { Text("Папка обмена") }
                        Text("  ID " + store.device.take(8), style = MaterialTheme.typography.labelLarge)
                    }
                    if (cards.isEmpty()) Text("Выберите общую папку с to_phone и from_phone. Назначьте это устройство в карточке занятия на ПК.",
                        modifier = Modifier.padding(vertical = 24.dp))
                    LazyColumn(verticalArrangement = Arrangement.spacedBy(10.dp)) {
                        items(cards, key = { it.id }) { item ->
                            ElevatedCard(onClick = { selected = item.id }, modifier = Modifier.fillMaxWidth()) {
                                Column(Modifier.padding(16.dp)) {
                                    Heading(item)
                                    Text(if (item.conflict.isNotEmpty()) "Конфликт" else if (item.pending > 0)
                                        "В очереди: ${item.pending}" else if (item.done) "Перекличка завершена" else "Перекличка")
                                }
                            }
                        }
                    }
                } else key(card.id) { Detail(card) }
            }
        }
    }

    @Composable
    private fun Heading(card: Card) {
        val data = card.data
        val groups = data.getJSONArray("groups").objects().joinToString { it.getString("name") }
        Text(data.getString("date") + "   " + data.getJSONObject("schedule").getString("time") + "   ·   " + groups,
            color = MaterialTheme.colorScheme.primary, style = MaterialTheme.typography.labelLarge)
        Text(data.getString("topic"), style = MaterialTheme.typography.titleLarge)
    }

    @Composable
    private fun Detail(card: Card) {
        var confirm by remember { mutableStateOf(false) }
        var correct by remember { mutableStateOf(0) }
        val students = card.students
        val present = students.count { it.getString("status") in listOf("present", "late") }
        val reason = when {
            card.conflict.isNotEmpty() -> "Конфликт: ${card.conflict}. Проверьте журнал на ПК."
            card.data.getString("device") != store.device -> "Просмотр · устройство не назначено"
            LocalDate.parse(card.data.getString("date")) > LocalDate.now() -> "Будущее занятие"
            card.data.getString("state") in listOf("cancelled","holiday","moved") -> "Занятие отменено или перенесено"
            else -> ""
        }
        val enabled = reason.isEmpty()
        var saveError by remember { mutableStateOf("") }
        fun save(student: Int, kind: String, status: String) {
            val now = Instant.now()
            lifecycleScope.launch {
                try {
                    updateCards { store.record(card.id, student, kind, status, now) }
                    saveError = ""
                    checks.trySend(Unit)
                } catch (e: CancellationException) {
                    throw e
                } catch (e: Exception) {
                    android.util.Log.e("Diary", "Ошибка сохранения", e)
                    saveError = "Не удалось записать действие. Проверьте состояние занятия."
                }
            }
        }
        Heading(card)
        if (saveError.isNotEmpty()) Text(saveError, color = MaterialTheme.colorScheme.error)
        Text("Присутствуют $present из ${students.size}", modifier = Modifier.padding(vertical = 6.dp))
        if (reason.isNotEmpty()) Text(reason, color = MaterialTheme.colorScheme.error)
        else if (!card.done) Button({ confirm = true }, Modifier.fillMaxWidth(), enabled = enabled) {
            Text("Завершить перекличку")
        } else Text("Перекличка завершена", color = MaterialTheme.colorScheme.primary)
        Spacer(Modifier.height(8.dp))
        LazyColumn(verticalArrangement = Arrangement.spacedBy(7.dp)) {
            items(students, key = { it.getInt("id") }) { student ->
                val sid = student.getInt("id")
                val status = student.getString("status")
                Surface(shape = MaterialTheme.shapes.medium) {
                    Row(Modifier.fillMaxWidth().padding(10.dp), verticalAlignment = Alignment.CenterVertically) {
                        Column(Modifier.weight(1f)) {
                            Text(student.getString("name"), style = MaterialTheme.typography.titleMedium)
                            Text(when (status) {
                                "present" -> "Присутствует"
                                "late" -> "Опоздание"
                                "excused" -> "Уважительная причина"
                                else -> if (card.done) "Отсутствует" else "Нет отметки"
                            }, style = MaterialTheme.typography.bodySmall)
                        }
                        if (status == "absent") {
                            val kind = if (card.done) "late" else "present"
                            FilledTonalButton({ save(sid, kind, kind) }, enabled = enabled) {
                                Text(if (card.done) "Опоздал" else "Здесь")
                            }
                        }
                        TextButton({ correct = sid }, enabled = enabled) { Text("Правка") }
                    }
                }
            }
        }
        if (confirm) AlertDialog(onDismissRequest = { confirm = false },
            title = { Text("Завершить перекличку?") },
            text = { Text("Состав занятия будет зафиксирован. Следующие прибытия учитываются как опоздания.") },
            confirmButton = { TextButton({ confirm = false; save(0, "finish", "") }, enabled = enabled) { Text("Завершить") } },
            dismissButton = { TextButton({ confirm = false }) { Text("Отмена") } })
        if (correct > 0) AlertDialog(onDismissRequest = { correct = 0 },
            title = { Text("Исправить отметку") }, text = {
                Column {
                    for ((code, label) in listOf("present" to "Присутствует", "absent" to "Отсутствует",
                        "excused" to "Уважительная причина")) {
                        TextButton({ save(correct, "correct", code); correct = 0 }, enabled = enabled) { Text(label) }
                    }
                }
            }, confirmButton = { TextButton({ correct = 0 }) { Text("Отмена") } })
    }
}
