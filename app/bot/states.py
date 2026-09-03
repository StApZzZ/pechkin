from aiogram.fsm.state import State, StatesGroup


class UserTopicFlow(StatesGroup):
    """Пользователь заводит свою тему в личке."""

    title = State()
    keywords = State()


class FeedFlow(StatesGroup):
    """Настройка площадки. В FSM-данных лежит feed_id."""

    add_place = State()   # ждём выбор чата кнопкой либо ID чата текстом
    custom_time = State()      # ввод своего времени ЧЧ:ММ
    custom_language = State()  # ввод своего языка саммари
    custom_thread = State()    # ввод топика форума (ссылка или номер)


class SourceFlow(StatesGroup):
    """Пользователь предлагает свой источник — заявка уходит на модерацию."""

    url = State()


class AdminFlow(StatesGroup):
    """Ввод значений в админке. В FSM-данных лежит id объекта или ключ параметра."""

    topic_title = State()
    topic_keywords = State()
    topic_rename = State()
    topic_edit_keywords = State()
    source_url = State()
    param_value = State()
    tag_merge = State()
