import asyncio
import sys
import base64
import json
import re
from datetime import datetime

from loguru import logger
from aiogram import Bot, Dispatcher, types
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.tools import tool
from langchain.agents import create_agent
from gspread import Client, service_account
from pydantic_settings import BaseSettings, SettingsConfigDict
from langchain_core.runnables.retry import RunnableRetry


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )

    DEBUG: bool = False

    TELEGRAM_TOKEN: str | None = None
    TELEGRAM_TOKEN_DEBUG: str | None = None
    
    SHEET_ID: str | None = None
    SHEET_ID_DEBUG: str | None = None
    
    CHAT_ID: int | None = None
    CHAT_ID_DEBUG: int | None = None
    
    ANTHROPIC_API_KEY: str
    GOOGLE_CREDENTIALS_JSON: str = "credentials.json"

    @property
    def telegram_token(self) -> str:
        if self.DEBUG and self.TELEGRAM_TOKEN_DEBUG:
            return self.TELEGRAM_TOKEN_DEBUG
        if not self.DEBUG and self.TELEGRAM_TOKEN:
            return self.TELEGRAM_TOKEN
        return self.TELEGRAM_TOKEN_DEBUG or self.TELEGRAM_TOKEN or ""

    @property
    def sheet_id(self) -> str:
        if self.DEBUG and self.SHEET_ID_DEBUG:
            return self.SHEET_ID_DEBUG
        if not self.DEBUG and self.SHEET_ID:
            return self.SHEET_ID
        return self.SHEET_ID_DEBUG or self.SHEET_ID or ""

    @property
    def chat_id(self) -> int:
        if self.DEBUG and self.CHAT_ID_DEBUG is not None:
            return self.CHAT_ID_DEBUG
        if not self.DEBUG and self.CHAT_ID is not None:
            return self.CHAT_ID
        return self.CHAT_ID_DEBUG or self.CHAT_ID or 0


settings = Settings()

bot = Bot(token=settings.telegram_token)
dp = Dispatcher()
gc: Client = service_account(filename=settings.GOOGLE_CREDENTIALS_JSON)


@tool
def record_transaction(
    amount: int,
    transaction_type: str,
    source_account: str,
    category: str,
    comment: str = "",
    original_message: str = "",
    sender: str = "",
    source: str = "text",
) -> str:
    """Записывает транзакцию в Google Sheets.

    • Первый лист: обновляет балансы (B1–B4)
    • Второй лист: добавляет строку лога:
      A № | B Дата | C Статья расходов | D Тип транзакции | E Счёт | 
      F Изменение счёта | G Изменение аванса | H Сообщение | I Отправитель
    """
    try:
        sp = gc.open_by_key(settings.sheet_id)
        balance_sheet = sp.get_worksheet(0)
        log_sheet = sp.get_worksheet(1)

        balance_values = balance_sheet.get("A1:B4")

        def parse_balance(val):
            if not val:
                return 0
            s = str(val).replace(" ₽", "").replace("\xa0", "").strip().replace(",", ".").replace(" ", "")
            try:
                return int(float(s))
            except:
                return 0

        current_balances = {}
        for row in balance_values:
            if row and len(row) >= 1:
                acc = row[0].strip()
                val = row[1] if len(row) > 1 else 0
                current_balances[acc] = parse_balance(val)

        if transaction_type.lower() == "аванс":
            delta_advance = amount
            delta_account = -amount
            current_balances["Аванс производства"] = current_balances.get("Аванс производства", 0) + amount
            if source_account in current_balances:
                current_balances[source_account] -= amount
        elif transaction_type.lower() == "расход":
            delta_advance = 0
            delta_account = -amount
            if source_account in current_balances:
                current_balances[source_account] -= amount
        else:
            return "❌ Неизвестный тип транзакции"

        balance_sheet.update(
            "B1:B4",
            [
                [current_balances.get("Аванс производства", 0)],
                [current_balances.get("Озон", 0)],
                [current_balances.get("Точка", 0)],
                [current_balances.get("ВБ", 0)],
            ],
            value_input_option="RAW"
        )

        now_str = datetime.now().strftime("%d.%m.%Y %H:%M")
        log_values = log_sheet.get_all_values()
        next_no = len(log_values) if len(log_values) > 0 else 1

        display_message = f"Скриншот" if source == "screenshot" else original_message

        log_row = [
            next_no,                    # A №
            now_str,                    # B Дата
            category,                   # C Статья расходов
            transaction_type,           # D Тип транзакции
            source_account,             # E Счёт
            delta_account,              # F Изменение счёта
            delta_advance,              # G Изменение аванса
            display_message,            # H Сообщение
            sender,                     # I Отправитель
        ]
        log_sheet.append_row(log_row, value_input_option="RAW")

        logger.info(f"✅ Проведено: {amount} | {transaction_type} | {category} | {source_account} | src:{source} (№{next_no})")

        return f"""✅ Проведено.

Аванс производства: {current_balances.get("Аванс производства", 0)} руб.
Озон: {current_balances.get("Озон", 0)} руб.
Точка: {current_balances.get("Точка", 0)} руб.
ВБ: {current_balances.get("ВБ", 0)} руб."""

    except Exception as e:
        logger.error(f"Ошибка записи в Sheets: {e}")
        return f"❌ Ошибка при записи в таблицу: {str(e)}"


llm_text = ChatAnthropic(
    model="claude-sonnet-4-20250514",
    api_key=settings.ANTHROPIC_API_KEY,
    temperature=0,
    max_tokens=1024,
)

llm_vision = ChatAnthropic(
    model="claude-sonnet-4-20250514",
    api_key=settings.ANTHROPIC_API_KEY,
    temperature=0,
    max_tokens=1024,
)

system_prompt_text = """Ты — умный ИИ-агент для Telegram-бота по учёту финансов.

У нас ровно четыре статьи баланса (первый лист Google Таблицы):
1) Аванс производства
2) Озон (банковский счёт)
3) Точка (банковский счёт)
4) ВБ (банковский счёт)

Все расходы идут либо в аванс производства, либо в обычный расход.

Правила разбора сообщения:
• "300к аванс дерево озон" → перевели 300 000 с Озона в аванс производства на дерево
• "50к наш логистика точка" → обычный расход 50 000 с Точки на логистику

Как разбирать:
а) сумма — целое число рублей. «к» = умножить на 1000 (300к = 300000).
б) «аванс» → transaction_type = "аванс"; «наш» → transaction_type = "расход"
в) счёт: «озон» → "Озон", «точка» → "Точка", «вб» → "ВБ"
г) оставшиеся слова → category (Статья расходов)

Обязательно вызови инструмент record_transaction с параметрами:
- amount: int
- transaction_type: "аванс" или "расход"
- source_account: "Озон" / "Точка" / "ВБ"
- category: Статья расходов
- comment: обычно ""
- original_message: точный текст сообщения
- sender: имя пользователя
- source: "text"

После вызова инструмента просто выведи его результат.
Если данных недостаточно — вежливо попроси уточнить по шаблону:
'Разбираю сообщение:
- Сумма: ***
- Тип: ***
- Счёт: ***
- Категория: ***
Не хватает: ...'

Без markdown, кратко, по делу."""


vision_prompt = """Ты извлекаешь данные из скриншота банковского платежа для учёта.

ПРАВИЛА:
1. Найди получателя платежа. Если в названии НЕТ "Экомебель" (ООО "Экомебель", "Экомебель", "Ekomebel") — верни ТОЛЬКО:
   ❌ Получатель не Экомебель: [название]. Пропускаю.

2. Если получатель содержит "Экомебель", извлеки ТОЛЬКО:
   - amount: сумма в рублях, целое число (300 000 или 300к → 300000)
   - source_account: определи по банку/счёту:
     • "Озон Банк", "Ozon", "ozon.ru" → "Озон"
     • "Точка", "Tochka", "tochka.com" → "Точка"
     • "Wildberries", "ВБ", "WB", "wildberries" → "ВБ"
     • Если банк неясен → верни: ❌ Не удалось определить счёт

3. Все платежи Экомебель автоматически:
   - transaction_type = "аванс"
   - category = "прочее"

4. Обязательно вызови инструмент record_transaction с параметрами:
    - amount: int
    - transaction_type: "аванс" или "расход"
    - source_account: "Озон" / "Точка" / "ВБ"
    - category: Статья расходов
    - comment: обычно ""
    - sender: имя пользователя
    - source: "screenshot"
4. После вызова инструмента просто выведи его результат.
Если данных недостаточно — вежливо попроси уточнить по шаблону:
'Разбираю сообщение:
- Сумма: ***
- Тип: ***
- Счёт: ***
- Категория: ***
Не хватает: ...'

Без markdown, кратко, по делу."""

agent_text = create_agent(
    llm_text,
    tools=[record_transaction],
    system_prompt=system_prompt_text,
)
agent_executor_text = RunnableRetry(bound=agent_text, max_attempts=3)

agent_vision = create_agent(
    llm_vision,
    tools=[record_transaction],
    system_prompt=vision_prompt,
)
agent_executor_vision = RunnableRetry(bound=agent_vision, max_attempts=3)


def _get_mime_type(file_unique_id: str) -> str:
    """Определяет MIME-тип по file_unique_id из Telegram"""
    if file_unique_id.startswith("AgAC"):
        return "image/jpeg"
    return "image/jpeg"

async def analyze_screenshot(photo: types.PhotoSize, sender: str) -> str:
    """Анализирует скриншот через vision-агента, который вызывает record_transaction"""
    try:
        file = await bot.get_file(photo.file_id)
        file_io = await bot.download_file(file.file_path)
        file_bytes = file_io.read()

        image_base64 = base64.b64encode(file_bytes).decode('utf-8')
        
        mime_type = _get_mime_type(photo.file_unique_id)
        
        data_url = f"data:{mime_type};base64,{image_base64}"
        
        messages = [
            SystemMessage(content=vision_prompt),
            HumanMessage(content=[
                {
                    "type": "image_url",
                    "image_url": {
                        "url": data_url
                    }
                },
                {
                    "type": "text",
                    "text": f"Проанализируй этот платёж. Отправитель: {sender}"
                }
            ])
        ]
        
        inputs = {"messages": messages}
        result = await agent_executor_vision.ainvoke(inputs)
        final_answer = result["messages"][-1].content.strip()
        
        return final_answer
        
    except Exception as e:
        logger.error(f"Ошибка анализа скриншота: {e}")
        return f"❌ Ошибка при обработке скриншота: {str(e)[:100]}..."



@dp.message(lambda msg: msg.text and not msg.text.startswith("/"))
async def handle_text_message(message: types.Message):
    """Обработка текстовых сообщений"""
    if message.chat.id != settings.chat_id:
        return

    text = message.text.strip()
    try:
        sender = message.from_user.full_name or "Неизвестный"
        date_str = message.date.strftime("%d.%m.%Y %H:%M:%S") if message.date else datetime.now().strftime("%d.%m.%Y %H:%M:%S")

        user_input = f"""Пользователь: {sender}
Дата и время: {date_str}
Сообщение: {text}"""

        inputs = {"messages": [HumanMessage(content=user_input)]}
        result = await agent_executor_text.ainvoke(inputs)
        final_answer = result["messages"][-1].content.strip()

        await message.reply(final_answer)
        logger.info(f"✅ Обработано от {sender}: {text[:60]}...")

    except Exception as e:
        logger.error(f"Ошибка агента (текст): {e}")
        await message.reply("❌ Произошла ошибка при обработке. Попробуйте ещё раз.")


@dp.message(lambda msg: msg.photo)
async def handle_screenshot(message: types.Message):
    """Обработка скриншотов платежей"""
    if message.chat.id != settings.CHAT_ID_DEBUG:
        return

    try:
        sender = message.from_user.full_name or "Неизвестный"
        photo = message.photo[-1]
        
        await bot.send_chat_action(chat_id=message.chat.id, action="typing")
        
        result = await analyze_screenshot(photo, sender)
        
        await message.reply(result)
        logger.info(f"✅ Обработан скриншот от {sender}")
        
    except Exception as e:
        logger.error(f"Ошибка обработки скриншота: {e}")
        await message.reply("❌ Ошибка при анализе скриншота. Попробуйте отправить чётче или опишите текстом: '300к аванс озон'.")


async def main():
    logger.info("Агент запущен")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())