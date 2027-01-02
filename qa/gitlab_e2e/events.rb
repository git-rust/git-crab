# frozen_string_literal: true

require 'json'

class GitCrabEvents
  RSpec::Core::Formatters.register self, :start, :message, :example_started, :example_finished, :dump_summary

  def initialize(output)
    @output = output
    @after_count = 0
    @source = File.expand_path('..', Dir.pwd) + '/'
  end

  def start(notification)
    @expected_count = notification.count
    emit('suite', RSpec.configuration.seed, @expected_count, !!RSpec.configuration.dry_run?)
  end

  AFTER_HOOKS = { after_suite_hook: 'after_suite', after_context_hook: 'after_context' }.freeze

  def message(notification)
    # RSpec 3.13 invokes this callback inside the hook's rescue block.
    error = $!
    return unless error

    stage = AFTER_HOOKS[RSpec.current_scope]
    if stage && outside_error?(notification)
      @after_count += 1
      @after_error = [stage, failure(error)]
    end

    return unless RSpec.current_scope == :before_suite_hook
    return unless notification.message.to_s.include?('An error occurred in a `before(:suite)` hook.')

    @setup_reason = case error.class.name
                    when 'QA::Runtime::User::InvalidCredentialsError', 'QA::Runtime::User::ExpiredPasswordError',
                         'RestClient::Unauthorized'
                      'authentication_failed'
                    else
                      failure(error)
                    end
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
             when :failed then failure(example.exception, example.id)
             when :skipped then 'upstream_skip'
             when :pending then 'upstream_pending'
             else ''
             end
    fields = ['finish', example.id, status, result.run_time, reason]
    fields << diagnostic(example.exception) if reason == 'exception'
    emit(*fields)
  end

  def dump_summary(summary)
    fields = ['summary', summary.example_count, summary.failure_count, summary.errors_outside_of_examples_count]
    if summary.example_count.zero? && summary.errors_outside_of_examples_count.positive? &&
        @setup_reason && @setup_reason != 'exception'
      fields << @setup_reason
    elsif summary.example_count.positive? && summary.example_count == @expected_count &&
        summary.errors_outside_of_examples_count == 1 && @after_count == 1
      fields << @after_error
    end
    emit(*fields)
  end

  private

  def outside_error?(notification)
    return false unless notification.is_a?(RSpec::Core::Notifications::MessageNotification)

    # Ordinary reporter messages can also arrive inside a rescue, with identical text.
    source = RSpec::Core::Reporter.instance_method(:notify_non_example_exception).source_location.first
    caller_locations(1, 10).any? do |frame|
      frame.base_label == 'notify_non_example_exception' && frame.path == source
    end
  end

  def emit(*fields)
    @output.puts JSON.generate(fields)
    @output.flush
  end

  HTTP_CODES = %w[400 401 403 404 409 422 429 500 502 503 504].freeze

  DIAGNOSTIC_CLASSES = %w[
    RuntimeError StandardError ArgumentError KeyError TypeError NameError NoMethodError IndexError
    FrozenError IOError EOFError Errno::ENOENT Errno::EACCES JSON::ParserError Timeout::Error
    Capybara::ExpectationNotMet Capybara::Ambiguous Capybara::ModalNotFound Capybara::WindowError
    Selenium::WebDriver::Error::WebDriverError Selenium::WebDriver::Error::TimeoutError
    Selenium::WebDriver::Error::StaleElementReferenceError Selenium::WebDriver::Error::ElementClickInterceptedError
    Selenium::WebDriver::Error::ElementNotInteractableError Selenium::WebDriver::Error::InvalidArgumentError
    QA::Page::Base::NoRequiredElementsError QA::Page::Validator::ValidationError
    QA::Page::Validatable::PageValidationError
    QA::Runtime::Browser::NotRespondingError QA::Runtime::User::InvalidTokenError
    QA::Runtime::User::InvalidCredentialsError QA::Runtime::Feature::SetFeatureError
    QA::Runtime::Feature::UnknownFeatureFlagError QA::Support::PageErrorChecker::PageError
    QA::Support::Run::CommandError QA::Support::Run::CommandTimeoutError QA::Service::Shellout::CommandError
    QA::Resource::Errors::ResourceNotFoundError QA::Resource::Errors::ResourceFabricationFailedError
    QA::Resource::Errors::ResourceUpdateFailedError QA::Resource::Errors::ResourceQueryError
    QA::Resource::Errors::ResourceNotDeletedError QA::Resource::Errors::ResourceURLMissingError
    QA::Resource::Errors::InternalServerError QA::Resource::Base::NoValueError
  ].freeze

  def diagnostic(error)
    exception = error.respond_to?(:all_exceptions) ? error.all_exceptions.first : error
    name = exception.class.name
    name = 'unknown' unless DIAGNOSTIC_CLASSES.include?(name)
    Array(exception&.backtrace_locations).each do |location|
      path = location.absolute_path
      next unless path && path.start_with?(@source)

      relative = path.delete_prefix(@source)
      next unless relative.match?(%r{\Aqa/qa/[A-Za-z0-9_/-]+\.rb\z})

      return [name, relative, location.lineno]
    end
    [name, nil, nil]
  end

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

  def feature_not_found?(response)
    body = response[/\A`(.*)`\.\z/m, 1]
    return false unless body&.include?('404')
    return true if body.strip.match?(/\A404(?: Not Found)?\z/i)

    data = JSON.parse(body)
    return false unless data.is_a?(Hash)

    codes = data.values_at('status', 'code').compact
    return codes.all? { |code| [404, '404'].include?(code) } unless codes.empty?

    data.values_at('error', 'message').any? { |text| text.is_a?(String) && text.casecmp?('404 Not Found') }
  rescue JSON::ParserError
    false
  end

  def failure(error, id = nil)
    rejected = false
    errors = error.respond_to?(:all_exceptions) ? error.all_exceptions : [error]
    errors.each do |exception|
      message = exception.message
      if exception.instance_of?(RuntimeError) && message.start_with?("Couldn't set application settings ") &&
          message.match?(/allow_local_requests_from_web_hooks_and_services[^}]*}, code: '422'/)
        return 'application_settings_422'
      end
      if exception.class.name == 'QA::Runtime::Feature::SetFeatureError' &&
          (match = /\ASetting feature flag hide_incident_management_features to (true|false) failed with /.match(message))
        return 'feature_flag_404' if feature_not_found?(match.post_match)

        rejected = true
      end
      if (!id || id.include?('/2_plan/email/trigger_email_notification_spec.rb[')) &&
          exception.class.name == 'QA::Support::Repeater::RetriesExceededError' &&
          Array(exception.backtrace).any? { |line| line.match?(%r{/2_plan/email/trigger_email_notification_spec\.rb:.*mailhog_json}) }
        return 'missing_notification'
      end
    end
    return 'feature_flag_rejected' if rejected

    errors.each do |exception|
      reason = category(exception)
      return reason if reason
    end
    'exception'
  end
end
