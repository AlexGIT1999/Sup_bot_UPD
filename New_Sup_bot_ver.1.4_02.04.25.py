import os
import logging
import ssl
import certifi
import aiohttp
import re
import html
from bs4 import BeautifulSoup
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from config import TOKEN, TRACKER_TOKEN, TRACKER_ORG_ID, TRACKER_QUEUE
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    filters,
    CallbackContext,
    ConversationHandler,
    CallbackQueryHandler,
)

# Настройка логирования
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Состояния для ConversationHandler
CHOOSING_ROLE, ENTER_INN, ENTER_FIO, DESCRIBE_PROBLEM, ATTACH_FILE, RATING = range(6)

# Глобальные переменные для хранения данных о задаче
current_task_id = None
last_comment_id = None

async def start(update: Update, context: CallbackContext):
    """Обработчик команды /start. Сбрасывает состояние и начинает заново."""
    global current_task_id, last_comment_id

    # Сбрасываем состояние задачи
    current_task_id = None
    last_comment_id = None
    context.user_data.clear()  # Очищаем user_data

    # Создаем клавиатуру для выбора роли
    keyboard = [
        [InlineKeyboardButton("Заказчик", callback_data='Заказчик')],
        [InlineKeyboardButton("Перевозчик", callback_data='Перевозчик')],
        [InlineKeyboardButton("Водитель", callback_data='Водитель')],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)

    # Отправляем сообщение с выбором роли
    await update.message.reply_text("Выберите вашу роль:", reply_markup=reply_markup)

    # Возвращаем состояние CHOOSING_ROLE
    return CHOOSING_ROLE

async def choose_role(update: Update, context: CallbackContext) -> int:
    """Обработчик выбора роли."""
    query = update.callback_query
    await query.answer()
    user_role = query.data

    context.user_data['role'] = user_role

    if user_role in ['Заказчик', 'Перевозчик']:
        await query.edit_message_text("Введите ИНН:")
        return ENTER_INN
    elif user_role == 'Водитель':
        await query.edit_message_text("Введите ФИО:")
        return ENTER_FIO
    else:
        await query.edit_message_text("Неизвестная роль. Пожалуйста, выберите роль из списка.")
        return CHOOSING_ROLE

async def enter_inn(update: Update, context: CallbackContext) -> int:
    """Обработчик ввода ИНН."""
    inn = update.message.text

    # Проверяем, что ИНН состоит только из цифр и имеет длину 10 или 12 символов
    if not re.match(r'^\d{10,12}$', inn):
        await update.message.reply_text("Введите корректный ИНН (10 или 12 цифр).")
        return ENTER_INN  # Возвращаемся к состоянию ввода ИНН

    # Если ИНН корректен, сохраняем его и переходим к следующему шагу
    context.user_data['inn'] = inn
    await update.message.reply_text("Опишите проблему:")
    return DESCRIBE_PROBLEM

async def enter_fio(update: Update, context: CallbackContext) -> int:
    """Обработчик ввода ФИО."""
    fio = update.message.text
    context.user_data['fio'] = fio
    await update.message.reply_text("Опишите проблему:")
    return DESCRIBE_PROBLEM

async def describe_problem(update: Update, context: CallbackContext) -> int:
    """Обработчик описания проблемы."""
    problem_description = update.message.text
    context.user_data['problem'] = problem_description

    # Создаем задачу сразу после описания проблемы
    try:
        await create_task_in_tracker(update, context)
        await update.message.reply_text(
            "Теперь вы можете прикрепить один или несколько файлов. "
            "Просто отправьте их как ФАЙЛ."
        )
        return ATTACH_FILE
    except Exception as e:
        await update.message.reply_text(f"Ошибка при создании задачи: {e}")
        return ConversationHandler.END

async def handle_files(update: Update, context: CallbackContext) -> int:
    """Обработчик файлов (может быть несколько)."""
    global current_task_id

    if not current_task_id:
        await update.message.reply_text("Ошибка: задача не создана. Пожалуйста, нажмите /start.")
        return ConversationHandler.END

    # Получаем файл
    document = update.message.document
    if not document:
        await update.message.reply_text("Пожалуйста, отправьте вложение как ФАЙЛ.")
        return ATTACH_FILE

    # Инициализируем счетчик файлов, если его нет
    if 'file_count' not in context.user_data:
        context.user_data['file_count'] = 0

    file = await document.get_file()
    file_path = f"temp_{document.file_name}"
    await file.download_to_drive(file_path)

    try:
        await add_comment_with_file(current_task_id, file_path)
        context.user_data['file_count'] += 1
        
        # Если это первый файл - сохраняем время первого файла
        if context.user_data['file_count'] == 1:
            context.user_data['first_file_time'] = update.message.date
        
        # Проверяем, были ли другие файлы в течение 5 секунд
        elif (update.message.date - context.user_data['first_file_time']).total_seconds() <= 5:
            # Это часть группы файлов - пока не отправляем сообщение
            pass
        else:
            # Прошло больше 5 секунд - считаем одиночным файлом
            await update.message.reply_text("Файл успешно прикреплен к задаче.")
            context.user_data['file_count'] = 0
            
    except Exception as e:
        await update.message.reply_text(f"Ошибка при загрузке файла: {e}")
    finally:
        if os.path.exists(file_path):
            os.remove(file_path)

    # Проверяем, нужно ли отправлять сообщение о группе файлов
    if context.user_data['file_count'] > 1 and 'file_check_job' not in context.user_data:
        # Запускаем отложенную проверку через 5 секунд
        context.user_data['file_check_job'] = context.job_queue.run_once(
            check_files_group,
            when=5,
            data={'chat_id': update.message.chat_id}
        )

    return ATTACH_FILE

async def check_files_group(context: CallbackContext):
    """Проверяет группу файлов и отправляет соответствующее сообщение."""
    job_data = context.job.data
    chat_id = job_data['chat_id']
    
    if 'file_count' in context.user_data and context.user_data['file_count'] > 1:
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"{context.user_data['file_count']} файлов успешно прикреплены к задаче."
        )
    
    # Сбрасываем счетчик
    context.user_data['file_count'] = 0
    context.user_data.pop('file_check_job', None)

async def skip_file(update: Update, context: CallbackContext) -> int:
    """Обработчик пропуска прикрепления файла."""
    # Если были файлы, но пользователь нажал skip до истечения 5 секунд
    if 'file_count' in context.user_data and context.user_data['file_count'] > 0:
        count = context.user_data['file_count']
        if count == 1:
            await update.message.reply_text("Файл успешно прикреплен к задаче.")
        else:
            await update.message.reply_text(f"{count} файлов успешно прикреплены к задаче.")
    
    # Очищаем состояние
    context.user_data.pop('file_count', None)
    context.user_data.pop('first_file_time', None)
    if 'file_check_job' in context.user_data:
        context.user_data['file_check_job'].schedule_removal()
        context.user_data.pop('file_check_job', None)
    
    await update.message.reply_text(
        "Вы завершили прикрепление файлов. Теперь вы можете продолжать переписку или дождаться ответа менеджера."
    )
    return ConversationHandler.END

async def create_task_in_tracker(update: Update, context: CallbackContext) -> int:
    """Создание задачи в Яндекс.Трекере."""
    global current_task_id

    role = context.user_data.get('role')
    inn = context.user_data.get('inn', '')
    fio = context.user_data.get('fio', '')
    problem_description = context.user_data.get('problem')

    # Сохраняем chat_id
    chat_id = update.message.chat_id
    context.user_data['chat_id'] = chat_id

    # Формируем summary и description задачи
    if role in ['Заказчик', 'Перевозчик']:
        summary = f"Проблема от {role} / {inn}"
    elif role == 'Водитель':
        summary = f"Проблема от {role} / {fio}"
    else:
        summary = f"Проблема от {role}"

    description = f"Роль: {role}\n"
    if role in ['Заказчик', 'Перевозчик']:
        description += f"ИНН: {inn}\n"
    elif role == 'Водитель':
        description += f"ФИО: {fio}\n"
    description += f"Описание проблемы: {problem_description}"

    try:
        task_data = await create_task(summary, description)
        task_id = task_data.get("id")
        current_task_id = task_id  # Сохраняем task_id в глобальной переменной
        context.user_data['current_task_id'] = task_id  # Сохраняем task_id в user_data

        await update.message.reply_text(f"Задача '{summary}' успешно направлена менеджеру поддержки.")
        
        # Запускаем задачу проверки комментариев для конкретного пользователя
        context.job_queue.run_repeating(
            check_comments,
            interval=10.0,
            first=0.0,
            data={"task_id": task_id, "chat_id": chat_id, "user_data": context.user_data}
        )
    except Exception as e:
        await update.message.reply_text(f"Ошибка при создании задачи: {e}")

    return ConversationHandler.END

async def create_task(summary, description):
    """Создание задачи в Яндекс.Трекере."""
    url = f"https://api.tracker.yandex.net/v2/issues/"
    headers = {
        "Authorization": f"OAuth {TRACKER_TOKEN}",
        "X-Cloud-Org-ID": TRACKER_ORG_ID,
        "Content-Type": "application/json",
    }
    data = {
        "queue": TRACKER_QUEUE,
        "summary": summary,
        "description": description,
    }
    # Создаем SSL-контекст с использованием сертификатов из certifi
    ssl_context = ssl.create_default_context(cafile=certifi.where())
    connector = aiohttp.TCPConnector(ssl=ssl_context)
    async with aiohttp.ClientSession(connector=connector) as session:
        async with session.post(url, headers=headers, json=data) as response:
            if response.status == 201:
                return await response.json()
            else:
                raise Exception(f"Ошибка при создании задачи: {await response.text()}")

async def upload_attachment(task_id, file_path):
    """Загрузка файла в задачу в Яндекс.Трекере."""
    if not os.path.exists(file_path):
        raise Exception(f"Файл {file_path} не найден.")

    url = f"https://api.tracker.yandex.net/v2/issues/{task_id}/attachments"
    headers = {
        "Authorization": f"OAuth {TRACKER_TOKEN}",
        "X-Cloud-Org-ID": TRACKER_ORG_ID,
    }

    # Создаем SSL-контекст с использованием сертификатов из certifi
    ssl_context = ssl.create_default_context(cafile=certifi.where())
    connector = aiohttp.TCPConnector(ssl=ssl_context)

    async with aiohttp.ClientSession(connector=connector) as session:
        with open(file_path, "rb") as file:
            form_data = aiohttp.FormData()
            form_data.add_field(
                name="file",
                value=file,
                filename=os.path.basename(file_path),
                content_type="application/octet-stream"
            )
            logger.info(f"Загружаю файл {file_path} в задачу {task_id}...")
            async with session.post(url, headers=headers, data=form_data) as response:
                if response.status == 201:  # Успешная загрузка
                    attachment_info = await response.json()
                    logger.info(f"Файл успешно загружен: {attachment_info}")
                    return attachment_info  # Возвращаем информацию о файле
                else:
                    error_text = await response.text()
                    raise Exception(f"Ошибка при загрузке файла: {error_text}")

async def add_comment_with_file(task_id, file_path):
    """Добавление комментария с файлом."""
    # Загружаем файл как вложение
    attachment_info = await upload_attachment(task_id, file_path)
    file_url = attachment_info["self"]  # Используем правильное поле для ссылки на файл

    # Создаем комментарий с ссылкой на файл
    comment_text = f"Файл от клиента во вложении"
    await add_comment(task_id, comment_text)

async def add_comment(task_id, comment_text):
    """Добавление комментария в задачу."""
    url = f"https://api.tracker.yandex.net/v2/issues/{task_id}/comments"
    headers = {
        "Authorization": f"OAuth {TRACKER_TOKEN}",
        "X-Cloud-Org-ID": TRACKER_ORG_ID,
        "Content-Type": "application/json",
    }
    data = {
        "text": comment_text,
    }
    # Создаем SSL-контекст с использованием сертификатов из certifi
    ssl_context = ssl.create_default_context(cafile=certifi.where())
    connector = aiohttp.TCPConnector(ssl=ssl_context)
    async with aiohttp.ClientSession(connector=connector) as session:
        async with session.post(url, headers=headers, json=data) as response:
            if response.status != 201:
                raise Exception(f"Ошибка при отправке комментария: {await response.text()}")

async def check_comments(context: CallbackContext):
    """Проверка новых комментариев и статуса задачи."""
    global current_task_id

    # Получаем данные из context.job.data
    task_id = context.job.data.get("task_id")
    chat_id = context.job.data.get("chat_id")
    user_data = context.job.data.get("user_data")
    last_comment_id = context.job.data.get("last_comment_id")

    if not task_id or not chat_id or not user_data:
        logger.error("Task ID, Chat ID или User Data не найдены в context.job.data.")
        return

    try:
        # Проверка статуса задачи
        task_status = await get_task_status(task_id)
        if task_status is None:
            logger.error("Не удалось получить статус задачи.")
            return

        if task_status == "closed":
            await context.bot.send_message(
                chat_id=chat_id,
                text="Ваша задача закрыта. Пожалуйста, оцените работу менеджера поддержки от 1 до 5 или нажмите /start для перезапуска бота.",
            )
            context.job.schedule_removal()  # Останавливаем задачу

            # Устанавливаем флаг оценки
            user_data['rating_in_progress'] = True

            # Сохраняем task_id в user_data для дальнейшего использования
            user_data['current_task_id'] = task_id

            return RATING  # Переходим в состояние RATING
        else:
            # Проверка новых комментариев
            comments = await get_comments(task_id)
            if comments is None:
                logger.error("Не удалось получить комментарии задачи.")
                return

            if comments:
                latest_comment = comments[-1]
                latest_comment_id = latest_comment.get("id")

                # Если last_comment_id не совпадает с последним комментарием
                if latest_comment_id != last_comment_id:
                    context.job.data["last_comment_id"] = latest_comment_id  # Обновляем last_comment_id
                    comment_text = latest_comment.get("text")

                    # Проверяем, начинается ли комментарий с тройного пробела
                    if comment_text.startswith("   "):
                        # Декодируем HTML-сущности и убираем лишние пробелы
                        cleaned_text = html.unescape(comment_text[3:].strip())
                        # Удаляем HTML-теги если они есть
                        soup = BeautifulSoup(cleaned_text, "html.parser")
                        cleaned_text = soup.get_text()
                        # Убираем повторяющиеся пробелы и переносы строк
                        cleaned_text = ' '.join(cleaned_text.split())

                        # Формируем сообщение для пользователя
                        manager_response = f"Сообщение от менеджера: {cleaned_text}"

                        # Отправляем сообщение пользователю
                        await context.bot.send_message(
                            chat_id=chat_id,
                            text=manager_response,
                        )
    except Exception as e:
        logger.error(f"Ошибка при проверке комментариев или статуса задачи: {e}", exc_info=True)

async def get_comments(task_id):
    """Получение комментариев задачи из Яндекс.Трекера."""
    url = f"https://api.tracker.yandex.net/v2/issues/{task_id}/comments"
    headers = {
        "Authorization": f"OAuth {TRACKER_TOKEN}",
        "X-Cloud-Org-ID": TRACKER_ORG_ID,
    }
    ssl_context = ssl.create_default_context(cafile=certifi.where())
    connector = aiohttp.TCPConnector(ssl=ssl_context)
    async with aiohttp.ClientSession(connector=connector) as session:
        async with session.get(url, headers=headers) as response:
            if response.status == 200:
                return await response.json()
            else:
                logger.error(f"Ошибка при получении комментариев: {await response.text()}")
                return None

async def handle_message(update: Update, context: CallbackContext):
    """Обработчик текстовых сообщений (для отправки комментариев)."""
    # Проверяем, не находится ли пользователь в состоянии оценки
    if context.user_data.get('rating_in_progress'):
        text = update.message.text
        if text == "/start":
            await start(update, context)
            return
        elif text.isdigit() and 1 <= int(text) <= 5:
            await handle_rating(update, context)
        else:
            await update.message.reply_text("Пожалуйста, введите оценку от 1 до 5 или нажмите /start для перезапуска бота.")
        return

    # Получаем current_task_id из user_data
    current_task_id = context.user_data.get('current_task_id')
    if not current_task_id:
        await update.message.reply_text("Сначала создайте задачу с помощью /start.")
        return

    # Получаем chat_id из user_data
    chat_id = update.message.chat_id
    context.user_data['chat_id'] = chat_id

    # Проверяем статус задачи
    try:
        task_status = await get_task_status(current_task_id)
        if task_status == "closed":
            await update.message.reply_text("Задача закрыта. Нажмите /start, чтобы создать новую задачу.")
            return
    except Exception as e:
        await update.message.reply_text(f"Ошибка при проверке статуса задачи: {e}")
        return

    message_text = update.message.text

    try:
        # Отправляем сообщение пользователя в трекер
        await add_comment(current_task_id, message_text)
        # Уведомляем пользователя
        await update.message.reply_text("Ваше сообщение отправлено в задачу! Ожидайте ответа менеджера.")
    except Exception as e:
        await update.message.reply_text(f"Ошибка при отправке сообщения: {e}")

async def handle_file_during_conversation(update: Update, context: CallbackContext):
    """Обработчик файлов во время переписки."""
    global current_task_id

    current_task_id = context.user_data.get('current_task_id')
    if not current_task_id:
        await update.message.reply_text("Сначала создайте задачу с помощью /start.")
        return

    # Получаем файл
    document = update.message.document
    if not document:
        await update.message.reply_text("Пожалуйста, отправьте файл как вложение.")
        return

    # Инициализируем счетчик файлов, если его нет
    if 'file_count' not in context.user_data:
        context.user_data['file_count'] = 0

    file = await document.get_file()
    file_path = f"temp_{document.file_name}"
    await file.download_to_drive(file_path)

    try:
        await add_comment_with_file(current_task_id, file_path)
        context.user_data['file_count'] += 1
        
        # Если это первый файл - сохраняем время первого файла
        if context.user_data['file_count'] == 1:
            context.user_data['first_file_time'] = update.message.date
        
        # Проверяем, были ли другие файлы в течение 5 секунд
        elif (update.message.date - context.user_data['first_file_time']).total_seconds() <= 5:
            # Это часть группы файлов - пока не отправляем сообщение
            pass
        else:
            # Прошло больше 5 секунд - считаем одиночным файлом
            await update.message.reply_text("Файл успешно прикреплен к задаче.")
            context.user_data['file_count'] = 0
            
    except Exception as e:
        await update.message.reply_text(f"Ошибка при загрузке файла: {e}")
    finally:
        if os.path.exists(file_path):
            os.remove(file_path)

    # Проверяем, нужно ли отправлять сообщение о группе файлов
    if context.user_data['file_count'] > 1 and 'file_check_job' not in context.user_data:
        # Запускаем отложенную проверку через 5 секунд
        context.user_data['file_check_job'] = context.job_queue.run_once(
            check_files_group,
            when=5,
            data={'chat_id': update.message.chat_id}
        )

async def cancel(update: Update, context: CallbackContext):
    """Обработчик отмены создания задачи."""
    global current_task_id
    if current_task_id:
        try:
            task_status = await get_task_status(current_task_id)
            if task_status != "closed":
                await update.message.reply_text("Создание задачи отменено.")
            else:
                await update.message.reply_text("Задача уже закрыта.")
        except Exception as e:
            await update.message.reply_text(f"Ошибка при проверке статуса задачи: {e}")
    else:
        await update.message.reply_text("Создание задачи отменено.")
    return ConversationHandler.END

async def get_task_status(task_id):
    """Получение текущего статуса задачи из Яндекс.Трекера."""
    url = f"https://api.tracker.yandex.net/v2/issues/{task_id}"
    headers = {
        "Authorization": f"OAuth {TRACKER_TOKEN}",
        "X-Cloud-Org-ID": TRACKER_ORG_ID,
    }
    ssl_context = ssl.create_default_context(cafile=certifi.where())
    connector = aiohttp.TCPConnector(ssl=ssl_context)
    async with aiohttp.ClientSession(connector=connector) as session:
        async with session.get(url, headers=headers) as response:
            if response.status == 200:
                task_info = await response.json()
                return task_info.get("status", {}).get("key")
            else:
                logger.error(f"Ошибка при получении статуса задачи: {await response.text()}")
                return None

async def ask_for_rating(update: Update, context: CallbackContext) -> int:
    """Запрос оценки у пользователя."""
    await update.message.reply_text("Пожалуйста, оцените работу менеджера поддержки от 1 до 5:")
    return RATING

async def handle_rating(update: Update, context: CallbackContext) -> int:
    """Обработка оценки пользователя."""
    text = update.message.text

    # Если пользователь нажимает /start, перезапускаем бота
    if text == "/start":
        await start(update, context)
        return ConversationHandler.END

    # Проверяем, что оценка является числом от 1 до 5
    if not text.isdigit() or int(text) < 1 or int(text) > 5:
        await update.message.reply_text("Пожалуйста, введите число от 1 до 5 или нажмите /start для перезапуска бота.")
        return RATING

    # Получаем current_task_id из user_data
    current_task_id = context.user_data.get('current_task_id')
    if not current_task_id:
        await update.message.reply_text("Ошибка: задача не найдена.")
        return ConversationHandler.END

    # Отправляем оценку в виде комментария к задаче
    try:
        comment_text = f"Оценка работы менеджера: {text}/5"
        await add_comment(current_task_id, comment_text)
        await update.message.reply_text("Спасибо за вашу оценку! Она добавлена в задачу. Чтобы создать новую задачу, нажмите /start.")
    except Exception as e:
        await update.message.reply_text(f"Ошибка при отправке оценки: {e}")
        return RATING

    # Сбрасываем состояние
    context.user_data.clear()
    return ConversationHandler.END

def main():
    """Запуск бота."""
    application = Application.builder().token(TOKEN).build()

    conv_handler = ConversationHandler(
        entry_points=[CommandHandler("start", start)],  # Команда /start
        states={
            CHOOSING_ROLE: [CallbackQueryHandler(choose_role)],
            ENTER_INN: [MessageHandler(filters.TEXT & ~filters.COMMAND, enter_inn)],  # Обработка ввода ИНН
            ENTER_FIO: [MessageHandler(filters.TEXT & ~filters.COMMAND, enter_fio)],
            DESCRIBE_PROBLEM: [MessageHandler(filters.TEXT & ~filters.COMMAND, describe_problem)],
            ATTACH_FILE: [
                MessageHandler(filters.Document.ALL, handle_files),
                CommandHandler("skip", skip_file),
            ],
            RATING: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, handle_rating),
            ],
        },
        fallbacks=[CommandHandler("start", start)],  # Команда /start доступна в любом состоянии
    )
    application.add_handler(conv_handler)

    # Обработчик текстовых сообщений, который работает только в контексте создания задачи
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    
    # Обработчик файлов во время переписки (не в состоянии ATTACH_FILE)
    application.add_handler(MessageHandler(filters.Document.ALL, handle_file_during_conversation))

    application.run_polling()

if __name__ == '__main__':
    main()