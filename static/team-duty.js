const assignmentDialog = document.getElementById("assignment-dialog");
const assignmentForm = assignmentDialog.querySelector("form");
const fields = assignmentForm.elements;
let editedEntry = null;

function updateAssignmentFields() {
  const isDuty = fields.kind.value === "duty";
  const singleOccurrence = editedEntry && editedEntry.repeat !== "once" && fields.scope.value === "once";
  const showRepeat = isDuty && !singleOccurrence;
  const repeating = showRepeat && fields.repeat.value !== "once";

  assignmentForm.querySelectorAll("[data-duty-only]").forEach((label) => {
    label.hidden = label.contains(fields.repeat) ? !showRepeat : !isDuty;
  });
  assignmentForm.querySelector("[data-repeat-end]").hidden = !repeating;
  const fullDay = [...fields.session.options].find((option) => option.value === "Full day");
  fullDay.disabled = fields.kind.value === "post";
  if (fullDay.disabled && fields.session.value === fullDay.value) {
    fields.session.value = assignmentDialog.dataset.restSession;
  }

  const day = fields.date.value;
  for (const option of fields.member.options) {
    const start = option.dataset.start;
    const end = option.dataset.end;
    option.disabled = Boolean(day && ((start && day < start) || (end && day >= end)));
  }
  if (fields.member.selectedOptions[0]?.disabled) {
    fields.member.value = "";
  }

  const description = assignmentForm.querySelector("[data-repeat-description]");
  description.hidden = !repeating || !day;
  if (!description.hidden) {
    const start = new Date(day + "T12:00:00");
    const weekday = start.toLocaleDateString(undefined, {weekday: "long"});
    if (fields.repeat.value === "weekly") {
      description.textContent = "Repeats every " + weekday + ".";
    } else if (fields.repeat.value === "monthly") {
      description.textContent = "Repeats on day " + start.getDate() + " of each month that has that date.";
    } else {
      const order = ["first", "second", "third", "fourth", "fifth"][Math.floor((start.getDate() - 1) / 7)];
      description.textContent = "Repeats on the " + order + " " + weekday + " of each month that has one.";
    }
  }
}

function openAssignment(button) {
  assignmentForm.reset();
  editedEntry = button.dataset.edit ? JSON.parse(button.dataset.edit) : null;
  fields.entry.value = editedEntry?.id ?? "";
  fields.occurrence.value = button.dataset.day;
  fields.date.value = button.dataset.day;
  fields.kind.value = editedEntry?.kind ?? button.dataset.add;
  fields.session.value = editedEntry?.session ?? (fields.kind.value === "post" ? assignmentDialog.dataset.restSession : "Full day");
  fields.member.value = editedEntry?.member ?? "";
  fields.repeat.value = editedEntry?.repeat ?? "once";
  fields.end.value = editedEntry?.end ?? "";
  if (editedEntry?.column || button.dataset.column) {
    fields.duty_column.value = editedEntry?.column ?? button.dataset.column;
  }
  assignmentForm.querySelector("[data-edit-scope]").hidden = !editedEntry || editedEntry.repeat === "once";
  assignmentForm.querySelector("[data-delete-assignment]").hidden = !editedEntry;
  assignmentDialog.querySelector("h2").textContent = editedEntry ? "Edit assignment" : "Add assignment";
  const conflicts = assignmentForm.querySelector("[data-assignment-conflicts]");
  conflicts.textContent = editedEntry?.conflicts?.join(". ") ?? "";
  conflicts.hidden = !conflicts.textContent;
  const alternatives = assignmentForm.querySelector("[data-assignment-alternatives]");
  alternatives.textContent = editedEntry?.alternatives?.length ? "Available team members: " + editedEntry.alternatives.join(", ") : "";
  alternatives.hidden = !alternatives.textContent;
  updateAssignmentFields();
  assignmentDialog.showModal();
}

fields.scope.addEventListener("change", () => {
  fields.date.value = fields.scope.value === "series" ? editedEntry.date : fields.occurrence.value;
});
assignmentForm.addEventListener("change", updateAssignmentFields);
document.querySelector(".team-duty").addEventListener("click", (event) => {
  const button = event.target.closest("button");
  if (!button) {
    return;
  }
  if (button.matches("[data-add], [data-edit]")) {
    openAssignment(button);
  } else if (button.dataset.openDialog) {
    document.getElementById(button.dataset.openDialog).showModal();
  } else if (button.matches("[data-close-dialog]")) {
    button.closest("dialog").close();
  } else if (button.matches("[data-open-settings]")) {
    const settings = document.getElementById("team-settings");
    settings.open = true;
    settings.scrollIntoView({block: "start"});
    settings.querySelector("summary").focus({preventScroll: true});
  }
});

document.getElementById("leave-preview")?.focus();
