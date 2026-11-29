import { describe, expect, it } from 'vitest';
import {
  EMPTY_SUBMISSION, canCancelSubmission, createFeedbackSubmissionJob, submissionReducer,
  submissionPhaseLabel, uploadProgressFor,
} from './feedbackSubmission';

describe('feedback submission job', () => {
  it('moves through preparing, uploading, submitting and done', () => {
    let state = createFeedbackSubmissionJob('job-1', 1000);
    expect(state.phase).toBe('preparing');
    expect(canCancelSubmission(state)).toBe(true);
    state = submissionReducer(state, { type: 'progress', progress: 35, phase: 'uploading' });
    expect(state.progress).toBe(35);
    state = submissionReducer(state, { type: 'progress', progress: 60, phase: 'submitting' });
    state = submissionReducer(state, { type: 'succeed', at: 2000 });
    expect(state.phase).toBe('done');
    expect(state.progress).toBe(100);
    expect(canCancelSubmission(state)).toBe(false);
  });

  it('never moves progress backwards and ignores updates after completion', () => {
    let state = createFeedbackSubmissionJob('job-2');
    state = submissionReducer(state, { type: 'progress', progress: 70 });
    state = submissionReducer(state, { type: 'progress', progress: 40 });
    expect(state.progress).toBe(70);
    const done = submissionReducer(state, { type: 'succeed' });
    expect(submissionReducer(done, { type: 'progress', progress: 10 })).toBe(done);
  });

  it('cancels and fails with terminal phases', () => {
    const job = createFeedbackSubmissionJob('job-3');
    const cancelled = submissionReducer(job, { type: 'cancel', at: 5 });
    expect(cancelled.phase).toBe('cancelled');
    expect(submissionReducer(cancelled, { type: 'succeed' })).toBe(cancelled);
    const failed = submissionReducer(createFeedbackSubmissionJob('job-4'), { type: 'fail', error: '网络错误' });
    expect(failed.phase).toBe('failed');
    expect(failed.error).toBe('网络错误');
    expect(submissionReducer(failed, { type: 'reset' })).toEqual(EMPTY_SUBMISSION);
  });

  it('maps attachment upload progress while reserving the last 10% for submit', () => {
    expect(uploadProgressFor(0, 4)).toBe(0);
    expect(uploadProgressFor(2, 4)).toBe(45);
    expect(uploadProgressFor(4, 4)).toBe(90);
    expect(submissionPhaseLabel('uploading')).toContain('上传');
  });
});
