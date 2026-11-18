from threading import Lock
from time import monotonic
from types import SimpleNamespace

from flask import Blueprint, current_app, jsonify, request
from flask_jwt_extended import get_jwt_identity, jwt_required
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.exceptions import BadRequest, Conflict, HTTPException, NotFound

from ..users.user_db import get_user_by_id
from . import tone_recognition
from .attempt_scoring import (
    SCORING_CONFIG, TIME_LIMIT_SEC, expire_if_timed_out, finish_attempt, question_done,
    record_guess, start_question, time_remaining,
)
from ..staff_placement.staff_placement import (
    TOTAL_QUESTIONS as STAFF_TOTAL_QUESTIONS,
    SUPPORTED_INSTRUMENTS as STAFF_SUPPORTED_INSTRUMENTS,
    check_answer as check_staff_answer,
    generate_question as generate_staff_question,
)
from .quizzes_db import complete_quiz_attempt, create_quiz_attempt
from .scoring import final_score


quizzes = Blueprint("quizzes", __name__)
staff_placement_quiz = SimpleNamespace(
    TOTAL_QUESTIONS=STAFF_TOTAL_QUESTIONS,
    SUPPORTED_INSTRUMENTS=STAFF_SUPPORTED_INSTRUMENTS,
    generate_question=generate_staff_question,
    check_answer=check_staff_answer,
)
QUIZ_TYPES = {
    "tone_recognition": tone_recognition,
    "staff_placement": staff_placement_quiz,
}
ATTEMPT_TTL_SECONDS = 60 * 60
# Active question state is local to this backend process.
active_attempts = {}
attempt_lock = Lock()

# Error handling for quiz endpoints, returning JSON instead of HTML.
@quizzes.errorhandler(HTTPException)
def handle_quiz_error(error):
    return jsonify({"Error": error.description}), error.code

# Read the request body as JSON, returning a dict or raising BadRequest if not valid.
def request_data():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise BadRequest("A JSON object is required")
    return data

# Validate that the request body contains a valid question number.
def question_number(data):
    number = data.get("question_number")
    if type(number) is not int or number < 1:
        raise BadRequest("A valid question number is required")
    return number


# Called while holding attempt_lock; cleanup runs when quiz requests come in.
def remove_expired_attempts(now):
    for attempt_id, attempt in list(active_attempts.items()):
        if now - attempt["last_activity"] >= ATTEMPT_TTL_SECONDS:
            del active_attempts[attempt_id]


# Called while holding attempt_lock so ownership checks and updates stay together.
# `now` is read once per request so timing, expiry and the response all agree.
def find_active_attempt(attempt_id, now):
    remove_expired_attempts(now)
    attempt = active_attempts.get(attempt_id)
    if attempt is None or attempt["user_id"] != get_jwt_identity():
        return None
    attempt["last_activity"] = now
    return attempt


def get_attempt(attempt_id, now):
    attempt = find_active_attempt(attempt_id, now)
    if attempt is None:
        raise NotFound("Quiz attempt not found. Please start the quiz again.")
    return attempt

# Check that the request is for the current question number, raising Conflict if not.
def check_current_question(attempt, number):
    if number != attempt["question_number"]:
        raise Conflict("This question is no longer current")


# Return display state, keeping scoring flags and ownership on the backend.
def attempt_response(attempt_id, attempt, now, **extra):
    return jsonify({
        "attempt_id": attempt_id,
        "quiz_type": attempt["quiz_type"],
        "instrument_id": attempt["instrument_id"],
        "question_number": attempt["question_number"],
        "total_questions": attempt["total_questions"],
        "question": attempt["question"],
        "first_try_correct": attempt["first_try_correct"],
        "answered_correctly": attempt["answered_correctly"],
        "completed": attempt["completed"],
        # Timing is server-side; the client only displays this countdown.
        "time_limit_sec": attempt["time_limit"],
        "time_remaining_sec": time_remaining(attempt, now),
        "timed_out": attempt["timed_out"],
        "question_score": attempt["question_score"],
        "final_score": attempt["final_score"],
        **extra,
    })


# Validate the quiz and instrument, save the attempt, and return the first question.
@quizzes.post("/start")
@jwt_required()
def start_quiz():
    data = request_data()
    quiz_type = data.get("quiz_type")
    if not isinstance(quiz_type, str) or quiz_type not in QUIZ_TYPES:
        raise BadRequest("Unsupported quiz type")
    instrument_id = data.get("instrument_id")
    if type(instrument_id) is not int or instrument_id < 1:
        raise BadRequest("A valid instrument ID is required")

    user_id = get_jwt_identity()
    try:
        user = get_user_by_id(user_id)
    except SQLAlchemyError:
        current_app.logger.error("Database failure while starting a quiz")
        return jsonify({"Error": "Unable to load your instruments. Please try again."}), 500
    if user is None:
        raise NotFound("The user cannot be found")
    module = QUIZ_TYPES[quiz_type]
    if not any(instrument["instrument_id"] == instrument_id
               and instrument["name"] in module.SUPPORTED_INSTRUMENTS
               for instrument in user["instruments"]):
        raise BadRequest("Choose a supported instrument from your profile")

    attempt = {
        "user_id": user_id,
        "quiz_type": quiz_type,
        "instrument_id": instrument_id,
        "instrument_name": next(item["name"] for item in user["instruments"]
                                 if item["instrument_id"] == instrument_id),
        "question_number": 1,
        "total_questions": module.TOTAL_QUESTIONS,
        "time_limit": TIME_LIMIT_SEC,
        "first_try_correct": 0,
        "question_scores": [],
        "final_score": None,
        "completed": False,
    }
    try:
        # Keep attempt IDs as strings in API responses and route lookups.
        attempt_id = str(create_quiz_attempt(
            user["user_id"], instrument_id, quiz_type, attempt["total_questions"]
        ))
    except SQLAlchemyError:
        current_app.logger.exception("Database failure while saving a new quiz attempt")
        return jsonify({"Error": "Unable to start the quiz. Please try again."}), 500

    with attempt_lock:
        now = monotonic()
        # Start the clock after the database work, right before the question is sent.
        question = (module.generate_question(attempt["instrument_name"])
                    if quiz_type == "staff_placement"
                    else module.generate_question())
        start_question(attempt, question, now)
        remove_expired_attempts(now)
        for old_id in list(active_attempts):
            old = active_attempts[old_id]
            if old["user_id"] == user_id and old["completed"]:
                del active_attempts[old_id]
        attempt["last_activity"] = now
        active_attempts[attempt_id] = attempt
        return attempt_response(attempt_id, attempt, now), 201


# Allow wrong guesses until the answer is correct or the server-side timer runs out.
@quizzes.post("/<attempt_id>/answer")
@jwt_required()
def answer_question(attempt_id):
    data = request_data()
    number = question_number(data)
    with attempt_lock:
        now = monotonic()
        attempt = get_attempt(attempt_id, now)
        check_current_question(attempt, number)
        if attempt["completed"]:
            raise Conflict("This attempt is already completed")
        module = QUIZ_TYPES[attempt["quiz_type"]]
        try:
            is_correct = module.check_answer(attempt["question"], data.get("answer"))
        except ValueError as error:
            raise BadRequest(str(error)) from error
        record_guess(attempt, data["answer"], is_correct, now)
        return attempt_response(attempt_id, attempt, now, is_correct=is_correct)

# Get the next question after a correct answer or a timeout, or repeat the current question if the previous response was lost.
@quizzes.post("/<attempt_id>/next")
@jwt_required()
def next_question(attempt_id):
    number = question_number(request_data())
    with attempt_lock:
        now = monotonic()
        attempt = get_attempt(attempt_id, now)
        if attempt["completed"]:
            raise Conflict("This attempt is already completed")
        # Repeating a Next request after a lost response must not skip a question.
        if number == attempt["question_number"] - 1:
            return attempt_response(attempt_id, attempt, now)
        check_current_question(attempt, number)
        expire_if_timed_out(attempt, now)
        if not question_done(attempt):
            raise Conflict("Answer correctly or wait for the timer before continuing")
        if number == attempt["total_questions"]:
            raise Conflict("Complete the attempt after the final question")
        module = QUIZ_TYPES[attempt["quiz_type"]]
        attempt["question_number"] += 1
        question = (module.generate_question(attempt["instrument_name"])
                    if attempt["quiz_type"] == "staff_placement"
                    else module.generate_question())
        start_question(attempt, question, now)
        return attempt_response(attempt_id, attempt, now)


# Save the result or replay the saved result when an attempt is already complete.
@quizzes.post("/<int:attempt_id>/complete")
@jwt_required()
def complete_quiz(attempt_id):
    number = question_number(request_data())
    if not 0 < attempt_id < 2**64:
        raise NotFound("Quiz attempt not found. Please start the quiz again.")

    active_attempt_id = str(attempt_id)
    points_earned = None
    first_try_correct = None
    with attempt_lock:
        now = monotonic()
        attempt = find_active_attempt(active_attempt_id, now)
        if attempt is not None:
            check_current_question(attempt, number)
            expire_if_timed_out(attempt, now)
            if number != attempt["total_questions"] or not question_done(attempt):
                raise Conflict("Finish every question before completing the quiz")
            if not attempt["completed"]:
                points_earned = round(final_score(attempt["question_scores"], SCORING_CONFIG))
                first_try_correct = attempt["first_try_correct"]

    try:
        saved_attempt = complete_quiz_attempt(
            attempt_id, int(get_jwt_identity()), points_earned, first_try_correct,
        )
    except SQLAlchemyError:
        current_app.logger.exception("Database failure while completing a quiz attempt")
        return jsonify({"Error": "Unable to save the quiz result. Please try again."}), 500

    if saved_attempt is None or saved_attempt["completed_at"] is None:
        raise NotFound("Quiz attempt not found. Please start the quiz again.")
    if number != saved_attempt["total_questions"]:
        raise Conflict("This question is no longer current")

    if attempt is not None:
        with attempt_lock:
            finish_attempt(attempt)
            return attempt_response(
                active_attempt_id, attempt, now, points_earned=saved_attempt["points_earned"],
            )

    # Only summary results remain when the active state has expired or the server restarted.
    return attempt_response(active_attempt_id, {
        **saved_attempt,
        "question_number": saved_attempt["total_questions"],
        "question": None,
        "answered_correctly": True,
        "completed": True,
        "time_limit": TIME_LIMIT_SEC,
        "timed_out": False,
        "question_score": None,
        "final_score": saved_attempt["points_earned"],
    }, now, points_earned=saved_attempt["points_earned"])
