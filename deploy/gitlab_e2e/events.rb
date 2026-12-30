# frozen_string_literal: true

require 'json'

class GitCrabEvents
  RSpec::Core::Formatters.register self, :start, :example_started, :example_finished, :dump_summary

  def initialize(output)
    @output = output
  end

  def start(notification)
    emit('suite', RSpec.configuration.seed, notification.count, !!RSpec.configuration.dry_run?)
  end

  def example_started(notification)
    example = notification.example
    # RSpec also emits example_started for every descendant of a failed before(:context).
    running = RSpec.current_example.equal?(example) && !example.skipped?
    emit(running ? 'start' : 'excluded', example.id, Time.now.to_f)
  end

  def example_finished(notification)
    example = notification.example
    result = example.execution_result
    status = result.status
    status = :skipped if result.example_skipped?
    reason = case status
             when :failed then failure(example)
             when :skipped then 'upstream_skip'
             when :pending then 'upstream_pending'
             else ''
             end
    emit('finish', example.id, status, result.run_time, reason)
  end

  def dump_summary(summary)
    emit('summary', summary.example_count, summary.failure_count, summary.errors_outside_of_examples_count)
  end

  private

  def emit(*fields)
    @output.puts JSON.generate(fields)
    @output.flush
  end

  HTTP_CODES = %w[400 401 403 404 409 422 429 500 502 503 504].freeze

  def category(error)
    name = error.class.name
    case name
    when 'RSpec::Expectations::ExpectationNotMetError'
      return 'assertion'
    when 'QA::Page::Base::ElementNotFound', 'Capybara::ElementNotFound', 'Selenium::WebDriver::Error::NoSuchElementError'
      return 'element_not_found'
    when 'Selenium::WebDriver::Error::SessionNotCreatedError', 'Selenium::WebDriver::Error::InvalidSessionIdError'
      return 'browser_session'
    when 'Errno::ECONNREFUSED', 'Errno::ECONNRESET', 'Errno::EHOSTUNREACH', 'Errno::ETIMEDOUT',
         'Net::OpenTimeout', 'Net::ReadTimeout', 'SocketError'
      return 'network_error'
    when 'QA::Support::Repeater::RetriesExceededError', 'QA::Support::Repeater::WaitExceededError'
      return 'wait_exceeded'
    end

    # CE qa/resource/api_fabricator.rb includes response bodies after the status.
    code = case name
           when 'QA::Resource::Errors::ResourceFabricationFailedError'
             error.message[/\A(?:Fabrication of|Deletion of|Updating) QA::Resource::[\w:]+ using the API failed \((\d+)\) with `/, 1]
           when 'QA::Resource::Errors::ResourceNotFoundError', 'QA::Resource::Errors::ResourceNotDeletedError'
             error.message[/\AResource at \S+ could not be (?:found|deleted) \((\d+)\): `/, 1]
           when 'QA::Resource::Errors::InternalServerError'
             error.message[/\AFailed to GET \S+ - \((\d+)\): `/, 1]
           end
    "http_#{code}" if HTTP_CODES.include?(code)
  end

  def failure(example)
    error = example.exception
    errors = error.respond_to?(:all_exceptions) ? error.all_exceptions : [error]
    errors.each do |exception|
      message = exception.message
      if message.start_with?("Couldn't set application settings ") &&
          message.match?(/allow_local_requests_from_web_hooks_and_services[^}]*}, code: '422'/)
        return 'application_settings_422'
      end
      if message.match?(/\ASetting feature flag hide_incident_management_features to (true|false) failed with /) &&
          message.match?(/\b404 Not Found\b|`404`|"(status|code)"\s*:\s*404\b/i)
        return 'feature_flag_404'
      end
      if example.id.include?('/2_plan/email/trigger_email_notification_spec.rb[') &&
          exception.class.name.to_s.end_with?('RetriesExceededError') &&
          Array(exception.backtrace).any? { |line| line.match?(/trigger_email_notification_spec\.rb:.*mailhog_json/) }
        return 'missing_notification'
      end
    end
    errors.each do |exception|
      reason = category(exception)
      return reason if reason
    end
    'exception'
  end
end
