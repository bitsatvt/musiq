from sqlalchemy import DateTime, Table, func, insert, select, update

from ..users.user_db import engine, get_session, metadata, users_table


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


# Lock the attempt so only its first successful completion can update the totals.
def complete_quiz_attempt(attempt_id, user_id, points_earned, first_try_correct):
    with get_session() as session, session.begin():
        attempt_query = select(quiz_attempts_table).where(
            quiz_attempts_table.c.attempt_id == attempt_id,
            quiz_attempts_table.c.user_id == user_id,
        ).with_for_update()
        attempt = session.execute(attempt_query).mappings().one_or_none()
        if attempt is None or attempt["completed_at"] is not None or points_earned is None:
            return attempt

        completed_at = session.execute(select(func.utc_timestamp(type_=DateTime))).scalar_one()
        duration_seconds = max(0, int((completed_at - attempt["started_at"]).total_seconds()))
        result = {
            "points_earned": points_earned,
            "first_try_correct": first_try_correct,
            "completed_at": completed_at,
        }
        session.execute(update(quiz_attempts_table).where(
            quiz_attempts_table.c.attempt_id == attempt_id,
        ).values(**result))

        session.execute(update(users_table).where(users_table.c.user_id == user_id).values(
            total_points=users_table.c.total_points + points_earned,
            total_quizzes_completed=users_table.c.total_quizzes_completed + 1,
            total_first_try_correct=users_table.c.total_first_try_correct + first_try_correct,
            total_questions_answered=users_table.c.total_questions_answered + attempt["total_questions"],
            total_quiz_time_seconds=users_table.c.total_quiz_time_seconds + duration_seconds,
        ))
    return {**attempt, **result}
