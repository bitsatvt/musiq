from sqlalchemy import Table, func, insert

from ..users.user_db import engine, get_session, metadata


quiz_attempts_table = Table("quiz_attempts", metadata, autoload_with=engine)


# Save an unfinished attempt and return its generated ID after commit.
def create_quiz_attempt(user_id, instrument_id, quiz_type, total_questions):
    with get_session() as session, session.begin():
        query = insert(quiz_attempts_table).values(
            user_id=user_id,
            instrument_id=instrument_id,
            quiz_type=quiz_type,
            total_questions=total_questions,
            started_at=func.utc_timestamp(),
        )
        result = session.execute(query)
        attempt_id = result.inserted_primary_key[0]
    return attempt_id
